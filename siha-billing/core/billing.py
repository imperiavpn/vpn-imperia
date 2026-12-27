"""Direct RUB payments. Prices are kopecks, percentage rates are basis points."""
from dataclasses import dataclass
from datetime import datetime
import re

MAX_SETTING = 2**53 - 1  # Exact JSON integer in the admin browser.


def integer(value, low=0, high=MAX_SETTING):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid integer amount or limit")


def normalize_code(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", value.strip()):
        raise ValueError("Invalid code")
    return value.strip().upper()


def portion(amount: int, bps: int) -> int:
    return (amount * bps + 5000) // 10000


@dataclass(frozen=True)
class Rules:
    threshold_kopecks: int = 10_000
    bonus_kopecks: int = 5_000
    rate_bps: int = 1000
    active_draw: str | None = None
    allow_referral: bool = False

    def __post_init__(self):
        integer(self.threshold_kopecks)
        integer(self.bonus_kopecks)
        integer(self.rate_bps, 0, 10000)
        if self.active_draw is not None:
            object.__setattr__(self, "active_draw", normalize_code(self.active_draw))
        if type(self.allow_referral) is not bool or (not self.active_draw and self.allow_referral):
            raise ValueError("Invalid draw policy")

    @property
    def spending_allowed(self) -> bool:
        return self.active_draw is None or self.allow_referral

    def reward(self, cash: int, *, qualified: bool) -> tuple[str, int] | None:
        integer(cash, 0, 2**63 - 1)
        if not cash:
            return None
        if qualified:
            return "share", portion(cash, self.rate_bps)
        if cash > self.threshold_kopecks:
            return "first", self.bonus_kopecks
        return None


@dataclass(frozen=True)
class Promo:
    code: str
    kind: str
    value: int
    max_uses: int
    expires_at: datetime
    enabled: bool = True

    def __post_init__(self):
        object.__setattr__(self, "code", normalize_code(self.code))
        if self.kind not in ("percent", "fixed") or type(self.enabled) is not bool:
            raise ValueError("Invalid promo")
        integer(self.value, 1, 10000 if self.kind == "percent" else MAX_SETTING)
        integer(self.max_uses, 1, 2**31 - 1)
        if not isinstance(self.expires_at, datetime) or self.expires_at.utcoffset() is None:
            raise ValueError("Expected promo expiration with time zone")

    def discount(self, price: int, at: datetime) -> int:
        if not self.enabled or at >= self.expires_at:
            raise ValueError("Inactive promo")
        amount = self.value if self.kind == "fixed" else portion(price, self.value)
        if not amount or not price:
            raise ValueError("No discount on this order")
        return min(amount, price)


@dataclass(frozen=True)
class Payment:
    """Trusted adapter input. The payment ID includes the provider namespace."""
    payment_id: str
    amount_kopecks: int
    successful: bool
    currency: str = "RUB"

    def __post_init__(self):
        integer(self.amount_kopecks, 1, 2**63 - 1)
        if self.currency != "RUB" or type(self.successful) is not bool:
            raise ValueError("Invalid payment metadata")
        if not isinstance(self.payment_id, str) or not re.fullmatch(
                r"[a-zA-Z0-9_.:-]{1,128}", self.payment_id):
            raise ValueError("Invalid payment reference")
