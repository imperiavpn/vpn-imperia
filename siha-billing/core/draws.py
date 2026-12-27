"""Pure ticket policy. All amounts and remainders are integer kopecks."""
from dataclasses import dataclass
import re

from core.billing import integer
from core.subscriptions import Order


@dataclass(frozen=True)
class Policy:
    extra_enabled: bool = False
    step_kopecks: int = 35_000

    def __post_init__(self):
        if type(self.extra_enabled) is not bool:
            raise ValueError("Invalid ticket switch")
        integer(self.step_kopecks, 1)

    def award(self, order: Order, remainder: int) -> tuple[int, int, int]:
        extra = 0
        if self.extra_enabled and order.cash_kopecks:
            extra, remainder = divmod(remainder + order.cash_kopecks, self.step_kopecks)
        return order.base_tickets, extra, remainder


def normalize_phone(value: str) -> str:
    if isinstance(value, str) and len(value) <= 48:
        phone = re.sub(r"[ ()-]", "", value)
        if re.fullmatch(r"\+?[0-9]{7,15}", phone):
            return phone
    raise ValueError("Invalid phone")
