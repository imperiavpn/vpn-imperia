"""UTC instants and local calendar boundaries, independent of host/session TZ."""
import asyncio
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
log = logging.getLogger(__name__)


def utc_now():
    return datetime.now(UTC)


def as_utc(value, *, legacy=False):
    if value.tzinfo is None or value.utcoffset() is None:
        if not legacy:
            raise ValueError("У времени отсутствует часовой пояс")
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def iso_utc(value):
    return as_utc(value).isoformat() if value is not None else None


def parse_instant(raw):
    return as_utc(datetime.fromisoformat(raw))


def _midnight(day, zone):
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)


def calendar_range(first, last, zone):
    """Both local dates inclusive. The returned UTC end is exclusive."""
    if last < first:
        raise ValueError("Конец периода раньше начала")
    return _midnight(first, zone), _midnight(last + timedelta(days=1), zone)


def period_bounds(period, zone, start="", end="", *, now=None):
    now = now or utc_now()
    today = now.astimezone(zone).date()
    if period == "custom":
        lower = date_boundary(start, zone) if start else now - timedelta(days=7)
        upper = date_boundary(end, zone, end=True) if end else now
        if lower >= upper:
            raise ValueError("Проверьте границы периода")
        return lower, upper
    if period == "today":
        return calendar_range(today, today, zone)
    if period in ("month", "year"):
        return _midnight(today.replace(month=1 if period == "year" else today.month, day=1), zone), now
    if period not in ("day", "week"):
        raise ValueError("Неизвестный период")
    return now - timedelta(days=1 if period == "day" else 7), now


def date_boundary(raw, zone, *, end=False):
    if len(raw) == 10:
        return _midnight(date.fromisoformat(raw) + timedelta(days=int(end)), zone)
    return parse_instant(raw)


@lru_cache(maxsize=256)
def _load_zone(name):
    return ZoneInfo(name)


async def browser_zone(request):
    """Resolve once per query. Never change session TZ for a browser."""
    name = request.query_params.get("tz", "")
    state = request.app.state
    try:
        if not re.fullmatch(r"[a-zA-Z0-9_+./-]{1,96}", name):
            raise ValueError("missing or malformed")
        if not hasattr(state, "utc_zone_names"):
            if not hasattr(state, "utc_zone_lock"):
                state.utc_zone_lock = asyncio.Lock()
            async with state.utc_zone_lock:
                if not hasattr(state, "utc_zone_names"):
                    async with asyncio.timeout(5):
                        async with state.db.acquire() as conn:
                            names = await conn.fetch("SELECT name FROM pg_timezone_names")
                    state.utc_zone_names = frozenset(r[0] for r in names)
        if name not in state.utc_zone_names:
            raise ValueError("unknown zone")
        zone = await asyncio.to_thread(_load_zone, name)
    except (ValueError, ZoneInfoNotFoundError, OSError, TimeoutError) as exc:
        # Keep diagnostics bounded even when a client submits arbitrary names.
        now = asyncio.get_running_loop().time()
        if now >= getattr(state, "utc_log_after", 0):
            log.warning("Timezone fallback tz=%r reason=%s suppressed=%s", name[:96],
                        type(exc).__name__, getattr(state, "utc_suppressed", 0))
            state.utc_log_after = now + 30
            state.utc_suppressed = 0
        else:
            state.utc_suppressed = getattr(state, "utc_suppressed", 0) + 1
        return UTC, {"effective_tz": "UTC", "tz_warning": "Часовой пояс недоступен. Используется UTC."}
    return zone, {"effective_tz": name}
