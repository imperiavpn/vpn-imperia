"""Время: в БД UTC, пользователю — МСК (боевая жалоба ноя-2026).

Колонки объявлены TIMESTAMP (без зоны), зона сессии Postgres — UTC (пин в
`core/db.create_pool`), значит в БД лежит UTC. Всё, что видит человек, обязано
конвертироваться в МСК ЧЕРЕЗ `core.utils.msk/msk_char` — раньше конверсию
копировали руками и в части запросов забывали, отчего одни экраны админки
показывали МСК, другие UTC (ровно −3 часа).
"""
import pathlib
import re

import pytest

from core.utils import DISPLAY_TZ, msk, msk_char, msk_dt

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_DIRS = ("api", "stores", "bot", "workers", "core")
# Колонки времени: TO_CHAR по ним без конверсии = показ UTC вместо МСК.
_TIME_COL = re.compile(
    r"TO_CHAR\(\s*(?!NOW\(\))([A-Za-z_][\w.]*)\s*,", re.I)
_IS_TIME = re.compile(r"(_at|_ts|^ts|_since|_until|_date)$", re.I)


def test_msk_wraps_naive_utc_column():
    assert msk("p.created_at") == (
        "(p.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow')")
    assert DISPLAY_TZ == "Europe/Moscow"


def test_msk_dt_aware_timestamptz():
    """timestamptz asyncpg отдаёт aware-UTC. Боевой замер дек-2026:
    21:37+00 → 00:37 МСК СЛЕДУЮЩЕГО дня (msk() дал бы 18:37 — другой день)."""
    from datetime import UTC, datetime
    got = msk_dt(datetime(2026, 9, 22, 21, 37, 21, tzinfo=UTC))
    assert got == datetime(2026, 9, 23, 0, 37, 21)
    assert got.tzinfo is None, "наружу отдаём naive, как и msk() в SQL"


def test_msk_dt_naive_treated_as_utc():
    """Колонка без зоны: в БД UTC (пин сессии). Боевая строка «Событий»."""
    from datetime import datetime
    assert msk_dt(datetime(2026, 12, 11, 16, 26, 26)) == \
        datetime(2026, 12, 11, 19, 26, 26)


def test_msk_dt_none_passthrough():
    assert msk_dt(None) is None


def test_msk_char_default_and_custom_format():
    assert msk_char("u.created_at", "DD.MM.YYYY") == (
        "TO_CHAR((u.created_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Moscow'), "
        "'DD.MM.YYYY')")
    assert msk_char("ts").endswith(", 'DD.MM.YYYY HH24:MI')")


@pytest.mark.parametrize("bad", ["created_at'", "x', 'y"])
def test_quote_in_column_rejected(bad):
    """Кавычка пришла бы только из нашего же исходника — это SQL-инъекция."""
    with pytest.raises(ValueError):
        msk(bad)


def test_quote_in_format_rejected():
    with pytest.raises(ValueError):
        msk_char("created_at", "DD'MM")


def test_no_raw_to_char_over_time_columns():
    """СТРАЖ: новый `TO_CHAR(<колонка времени>, …)` без конверсии не пройдёт CI.

    Ловит именно то, из-за чего возник баг: запрос написали, про МСК забыли.
    Разрешено: уже сконвертированное выражение (`… AT TIME ZONE …`, алиас
    `*_msk`) и `TO_CHAR(NOW() AT TIME ZONE …)`.
    """
    offenders: list[str] = []
    for d in _DIRS:
        for path in (_ROOT / d).rglob("*.py"):
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.lstrip()
                if stripped.startswith("#"):
                    continue                      # пояснения в комментариях — не SQL
                if "AT TIME ZONE" in line or "msk_char(" in line:
                    continue
                for col in _TIME_COL.findall(line):
                    name = col.split(".")[-1]
                    if name.endswith("_msk") or not _IS_TIME.search(name):
                        continue
                    offenders.append(f"{path.relative_to(_ROOT)}:{i}: {line.strip()[:80]}")
    assert not offenders, (
        "TO_CHAR по колонке времени без перевода в МСК — используй "
        "core.utils.msk_char:\n" + "\n".join(offenders))
