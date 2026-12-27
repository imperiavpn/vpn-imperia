"""Shared term pricing. All amounts are whole kopecks, all instants are UTC."""
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta


def _positive(value: int) -> bool:
    return type(value) is int and 0 < value <= 2**31 - 1


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("An explicit time zone is required")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class Tier:
    device_limit: int
    total_kopecks: int

    def __post_init__(self):
        if not _positive(self.device_limit):
            raise ValueError("Invalid device limit")
        if type(self.total_kopecks) is not int or not 0 <= self.total_kopecks < 2**63:
            raise ValueError("Invalid price in kopecks")


@dataclass(frozen=True)
class Tariff:
    name: str
    duration_days: int
    tiers: tuple[Tier, ...]

    def __post_init__(self):
        if not self.name.strip() or not _positive(self.duration_days) or not self.tiers:
            raise ValueError("Tariff requires a name, duration and at least one tier")
        ordered = tuple(sorted(self.tiers, key=lambda x: x.device_limit))
        for a, b in zip(ordered, ordered[1:], strict=False):
            if a.device_limit == b.device_limit or a.total_kopecks >= b.total_kopecks:
                raise ValueError("Device limits and prices must increase together")
        object.__setattr__(self, "tiers", ordered)

    def tier(self, devices: int) -> Tier:
        if _positive(devices):
            for tier in self.tiers:
                if tier.device_limit == devices:
                    return tier
        raise ValueError("Tier not offered by this tariff")


@dataclass(frozen=True)
class Period:
    starts_at: datetime
    ends_at: datetime
    tier: Tier

    def __post_init__(self):
        start, end = _utc(self.starts_at), _utc(self.ends_at)
        if end <= start or (end - start) % timedelta(days=1):
            raise ValueError("Expected a positive whole number of 24-hour days")
        object.__setattr__(self, "starts_at", start)
        object.__setattr__(self, "ends_at", end)

    def active_at(self, instant: datetime) -> bool:
        return self.starts_at <= _utc(instant) < self.ends_at

    def upgrade(self, tariff: Tariff, devices: int, at: datetime) -> tuple["Period", int]:
        if not self.active_at(at):
            raise ValueError("No current period")
        if ((self.ends_at - self.starts_at).days != tariff.duration_days
                or self.tier != tariff.tier(self.tier.device_limit)):
            raise ValueError("Tariff no longer matches the purchased period")
        selected = tariff.tier(devices)
        if selected.device_limit <= self.tier.device_limit:
            raise ValueError("Only a higher tier can be applied mid-period")
        # Use the exact time remaining and round once, half up, without float arithmetic.
        remaining = (self.ends_at - _utc(at)) // timedelta(microseconds=1)
        full = (self.ends_at - self.starts_at) // timedelta(microseconds=1)
        delta = selected.total_kopecks - self.tier.total_kopecks
        charge = (delta * remaining + full // 2) // full
        if not charge:
            raise ValueError("Upgrade charge below one kopeck")
        return replace(self, tier=selected), charge


def next_period(tariff: Tariff, devices: int, at: datetime,
                *, paid_until: datetime | None = None) -> Period:
    """Append a renewal to the paid tail. A lapsed subscription starts at confirmation."""
    start = _utc(at)
    if paid_until is not None:
        start = max(start, _utc(paid_until))
    return Period(start, start + timedelta(days=tariff.duration_days), tariff.tier(devices))
