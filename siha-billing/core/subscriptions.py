"""Shared term pricing. All amounts are whole kopecks, all instants are UTC."""
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID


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
    base_tickets: int = 0

    def __post_init__(self):
        if type(self.base_tickets) is not int or not 0 <= self.base_tickets < 2**31:
            raise ValueError("Invalid ticket count")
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
    return term(tariff.duration_days, tariff.tier(devices), at, paid_until)


def term(days: int, tier: Tier, at: datetime, paid_until: datetime | None) -> Period:
    start = _utc(at)
    if paid_until is not None:
        start = max(start, _utc(paid_until))
    return Period(start, start + timedelta(days=days), tier)


@dataclass(frozen=True)
class TrialSettings:
    enabled: bool = False
    duration_days: int = 3
    price_kopecks: int = 0
    base_tickets: int = 0

    def __post_init__(self):
        if type(self.base_tickets) is not int or not 0 <= self.base_tickets < 2**31:
            raise ValueError("Invalid ticket count")
        if type(self.enabled) is not bool:
            raise ValueError("Invalid trial switch")
        if not _positive(self.duration_days) or self.duration_days > 3650:
            raise ValueError("Invalid trial duration")
        if type(self.price_kopecks) is not int or not 0 <= self.price_kopecks <= 2**53 - 1:
            raise ValueError("Invalid trial price")


QUOTE_TTL = timedelta(minutes=15)


@dataclass(frozen=True)
class Invoice:
    order_id: UUID
    amount_kopecks: int
    expires_at: datetime
    currency: str = "RUB"


@dataclass(frozen=True)
class Order:
    order_id: UUID
    user_id: int
    operation: str
    tariff_id: int
    duration_days: int
    device_limit: int
    total_kopecks: int
    due_kopecks: int
    created_at: datetime
    expires_at: datetime
    upgrade_period_id: int | None = None
    previous_limit: int | None = None
    previous_end: datetime | None = None
    cancelled_at: datetime | None = None
    confirmed_at: datetime | None = None
    promo_code: str | None = None
    discount_kopecks: int = 0
    referral_kopecks: int = 0
    draw_code: str | None = None
    base_tickets: int = 0

    @property
    def cash_kopecks(self) -> int:
        return self.due_kopecks - self.discount_kopecks - self.referral_kopecks

    def status(self, at: datetime) -> str:
        if self.confirmed_at is not None:
            return "confirmed"
        if self.cancelled_at is not None:
            return "cancelled"
        return "expired" if _utc(at) >= self.expires_at else "pending"

    def invoice_at(self, at: datetime) -> Invoice:
        if self.cash_kopecks <= 0 or _utc(at) < self.created_at or self.status(at) != "pending":
            raise ValueError("No outstanding invoice")
        return Invoice(self.order_id, self.cash_kopecks, self.expires_at)

    def check_confirmation(self, paid_kopecks: int, at: datetime) -> bool:
        if type(paid_kopecks) is not int or paid_kopecks != self.cash_kopecks:
            raise ValueError("Payment amount does not match the order")
        if self.confirmed_at is not None:
            return False
        if _utc(at) < self.created_at or self.status(at) != "pending":
            raise ValueError("Order is no longer payable")
        return True


def quote(*, order_id: UUID, user_id: int, operation: str, tariff_id: int,
          tariff: Tariff, devices: int, at: datetime, is_trial: bool,
          tail=None, current=None) -> Order:
    """Price a request against locked account state and a published tariff version."""
    at = _utc(at)
    if operation not in {"trial", "purchase", "renew", "upgrade"}:
        raise ValueError("Unknown operation")
    if is_trial != (operation == "trial"):
        raise ValueError("Wrong offer type")
    has_regular_term = tail is not None and not tail["is_trial"]
    if operation == "trial" and (tail is not None or devices != 1):
        raise ValueError("Trial only available to new subscribers on one device")
    if operation == "purchase" and has_regular_term:
        raise ValueError("Existing subscriptions must be renewed")
    if operation == "renew" and not has_regular_term:
        raise ValueError("No previous purchase")
    tier = tariff.tier(devices)
    due = tier.total_kopecks
    expiry = at + QUOTE_TTL
    period_id = None
    previous = tail
    if operation == "upgrade":
        if not current or current["tariff_id"] != tariff_id:
            raise ValueError("No matching current tariff")
        old = Period(current["starts_at"], current["ends_at"],
                     Tier(current["device_limit"], current["total_kopecks"]))
        _, due = old.upgrade(tariff, devices, at)
        expiry = min(expiry, old.ends_at)
        period_id = current["id"]
        previous = current
    if not is_trial and not due:
        raise ValueError("Only trials can be free")
    return Order(order_id, user_id, operation, tariff_id, tariff.duration_days,
                 devices, tier.total_kopecks, due, at, expiry, period_id,
                 previous["device_limit"] if previous else None,
                 previous["ends_at"] if previous else None,
                 base_tickets=0 if operation == "upgrade" else tariff.base_tickets)
