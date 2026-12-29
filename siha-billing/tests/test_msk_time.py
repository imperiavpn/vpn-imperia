"""UTC storage and browser-local calendar regressions."""
from datetime import datetime, date, timedelta, UTC
import logging
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import pytest
from core.time_utils import calendar_range, period_bounds, parse_instant, iso_utc, browser_zone
from core.log_setup import UTCFormatter


@pytest.mark.parametrize("zone,hour", [("UTC", 0), ("Europe/Moscow",21), ("Asia/Almaty",19)])
def test_local_calendar(zone, hour):
    day = date(2026,12,27)
    a, b = calendar_range(day, day, ZoneInfo(zone))
    assert a.hour == hour and b-a == timedelta(days=1)
    assert a.day == (27 if not hour else 26)
    assert a.tzinfo == b.tzinfo == UTC
    assert (a, b) == period_bounds("custom", ZoneInfo(zone), str(day), str(day))


@pytest.mark.parametrize("day,hours", [(date(2026,3,29),23),(date(2026,10,25),25),
                                        (date(2024,2,29),24),(date(2026,12,31),24)])
def test_dst_calendar(day, hours):
    a,b = calendar_range(day,day,ZoneInfo("Europe/Berlin"))
    assert b-a == timedelta(hours=hours)


def test_require_offset():
    assert iso_utc(parse_instant("2026-03-01T04:30:00+05:00")) == "2026-02-28T23:30:00+00:00"
    assert iso_utc(None) is None
    with pytest.raises(ValueError):
        parse_instant("2026-02-01T07:30:00")
    with pytest.raises(ValueError):
        period_bounds("custom",UTC,"2026-02-05","2026-02-04")
    record = logging.LogRecord("qa",20,"",1,"ok",(),None)
    assert UTCFormatter("%(asctime)s").format(record).endswith("Z")


@pytest.mark.asyncio
async def test_bad_zone_visible(caplog):
    req=SimpleNamespace(query_params={"tz":"Unknown/Invalid"},
        app=SimpleNamespace(state=SimpleNamespace(utc_zone_names={"UTC"})))
    with caplog.at_level(logging.WARNING):
        zone,meta=await browser_zone(req)
    assert zone == UTC and meta["tz_warning"] and meta["effective_tz"]=="UTC"
    assert "Timezone fallback" in caplog.text


def test_no_moscow_or_naive_clock_in_services():
    root=Path(__file__).resolve().parents[1]
    for folder in ("api","bot","stores","workers","core"):
        for path in (root/folder).rglob("*.py"):
            source=path.read_text("utf-8")
            assert "Europe/Moscow" not in source, path
            assert ".utcnow()" not in source, path
