"""Phase 5 — тунаблы БС/обход-тарифа из business_settings (hot-reload, правятся
в админке → Файлы → business_settings.json). Один источник правды: НИКАКОГО
хардкода чисел/имён в вызывающем коде (правило проекта). Дефолты — здесь.

Читается через core.business_settings.get* (fallback: business_settings.json →
.env → дефолт), поэтому меняются без рестарта (Redis pub/sub invalidate).
"""
from __future__ import annotations

from core import business_settings as _bs

# Сетка цен по числу юзеров N. ⚠️ С окт-2026 цена тарифа берётся ИСКЛЮЧИТЕЛЬНО из
# его собственной сетки (plans.price_tiers) — `bypass.effective_tier_prices` больше
# НЕ откатывается на эту дефолтную сетку (требование владельца: тиры только из
# тарифа). Эта карта НЕ источник цены (пропуск 3 здесь уже ни на что не влияет);
# `tier_prices()` оставлен как легаси/совместимость вызовов, результат игнорируется.
_DEFAULT_TIER_PRICES: dict = {"1": 200, "2": 350, "4": 480, "5": 550, "6": 600}
# Эмодзи-имена контейнеров обхода (клиент видит их в списке; всегда внизу).
# auto_suffix БЕЗ ведущего пробела — по UI пользователя «Нидерланды(АВТО…)».
# (get_str всё равно strip'ает пробелы по краям, так что ведущий пробел не выжил бы.)
_DEFAULT_AUTO_SUFFIX = "(АВТО🏳️/📵LTE)"
_DEFAULT_SVOBODA_NAME = "📵LTE/🏳️СВОБОДА🏳️/📵LTE"
# Имя контейнера тестируемого CDN-фронта (несколько тестовых → суффикс -2/-3…).
_DEFAULT_TESTING_NAME = "Тестирование"


def tier_prices() -> dict:
    """Карта {N: цена/мес}. dict → отдаём как есть; иначе дефолт."""
    v = _bs.get("BYPASS_TIER_PRICES", _DEFAULT_TIER_PRICES)
    return v if isinstance(v, dict) else _DEFAULT_TIER_PRICES


def speed_base_mbit() -> float:
    return _bs.get_float("BYPASS_SPEED_BASE_MBIT", 5.0)


def speed_step_mbit() -> float:
    return _bs.get_float("BYPASS_SPEED_STEP_MBIT", 2.5)


def default_quota_gb() -> int:
    return _bs.get_int("BYPASS_QUOTA_GB", 20)


def overage_price_per_gb() -> float:
    """Цена докупки сверх квоты (₽/ГБ). Себестоимость ~2,2 ₽/ГБ → дефолт 4."""
    return _bs.get_float("BYPASS_OVERAGE_PRICE_GB", 4.0)


def gb_pack_size() -> int:
    return _bs.get_int("BYPASS_GB_PACK", 10)


def gb_packs() -> list[int]:
    """Наборы кнопок докупки (ГБ) — список пресетов для бота/ЛК. Правится в
    business_settings `BYPASS_GB_PACKS` (строка "1,5,10" или JSON-массив [1,5,10]);
    цена каждого = N × `overage_price_per_gb`. Пусто/мусор → [1,5,10]."""
    v = _bs.get("BYPASS_GB_PACKS", "1,5,10")
    items = v if isinstance(v, list) else str(v).split(",")
    out: list[int] = []
    for p in items:
        try:
            n = int(str(p).strip())
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out or [1, 5, 10]


def period_days() -> int:
    return _bs.get_int("BYPASS_PERIOD_DAYS", 30)


def auto_suffix() -> str:
    return _bs.get_str("BYPASS_AUTO_SUFFIX", _DEFAULT_AUTO_SUFFIX) or _DEFAULT_AUTO_SUFFIX


def svoboda_name() -> str:
    return _bs.get_str("BYPASS_SVOBODA_NAME", _DEFAULT_SVOBODA_NAME) or _DEFAULT_SVOBODA_NAME


def testing_name() -> str:
    return _bs.get_str("BYPASS_TESTING_NAME", _DEFAULT_TESTING_NAME) or _DEFAULT_TESTING_NAME


def exit_path_prefix() -> str:
    return _bs.get_str("BYPASS_EXIT_PATH_PREFIX", "/exit-") or "/exit-"
