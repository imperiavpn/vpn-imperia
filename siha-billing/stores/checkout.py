"""Checkout for one account. All I/O is supplied by the caller."""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from core import imperia


class PaymentError(ValueError):
    """Invalid or refused simulated invoice."""


class Gateway(Protocol):
    async def __call__(self, *, user_id: int, amount: float, method: dict | None) -> dict: ...


async def request_invoice(gateway: Gateway, user_id: int, amount: float,
                          method: dict | None = None) -> dict:
    """Validate the local simulator response before returning its URL."""
    result = await gateway(user_id=user_id, amount=amount, method=method)
    if not result.get("transactionId") or not result.get("url"):
        raise PaymentError("Провайдер не вернул номер или ссылку на оплату.")
    if not result["url"].startswith(imperia.SITE + "/"):
        raise PaymentError("Внешняя ссылка оплаты недоступна на локальном стенде.")
    return result


@dataclass(frozen=True)
class Integrations:
    invoice: Gateway
    telegram: Callable[[int, str, dict], Awaitable[None]]
    email: Callable[[int, str, str], Awaitable[None]]
    set_access: Callable[[int, bool], Awaitable[None]]
    resolve: Callable[[], str]
    geodata: Callable[[str], bytes]
    link: Callable[[str], str]


@dataclass
class Order:
    reference: str
    amount: Decimal
    url: str
    status: str = "pending"


@dataclass
class Checkout:
    """Direct-payment demo for local exercises. Never shared across processes."""
    user_id: int
    services: Integrations
    orders: dict[str, Order] = field(default_factory=dict)
    expires_at: datetime | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    # Keep failed effects pending. Completed deliveries won't be replayed.
    pending: dict[tuple[str, str], Callable[[], Awaitable[None]]] = field(default_factory=dict)

    async def order(self, amount: Decimal) -> Order:
        if not amount.is_finite() or amount <= 0 or amount > 100000 or amount != round(amount, 2):
            raise ValueError("Invalid order amount")
        invoice = await request_invoice(self.services.invoice, self.user_id, float(amount))
        ref = invoice["transactionId"]
        if ref in self.orders:
            raise ValueError("Duplicate invoice")
        order = Order(ref, amount, invoice["url"])
        self.orders[ref] = order
        return order

    def payment_event(self, ref: str, amount: Decimal, status: str) -> bool:
        """No await between checking the order, recording payment and queueing receipts."""
        order = self.orders[ref]
        if order.amount != amount:
            raise ValueError("Incorrect payment amount")
        if order.status != "pending":
            return False
        if status == "canceled":
            order.status = status
            return False
        if status != "confirmed":
            return False
        subject = "VPN Imperia · Оплата подписки"
        text = f"Оплата подписки принята. Сумма {amount:.2f} ₽."
        body = text + "\n" + self.services.link("cabinet")
        keyboard = {"inline_keyboard": [
            [{"text": "Личный кабинет", "url": self.services.link("cabinet")}],
            [{"text": "Поддержка", "url": self.services.link("support")}],
        ]}
        order.status = status
        self.pending[ref, "telegram"] = lambda: self.services.telegram(self.user_id, text, keyboard)
        self.pending[ref, "email"] = lambda: self.services.email(self.user_id, subject, body)
        return True

    async def deliver(self):
        async with self._lock:
            for key in list(self.pending):
                await self.pending[key]()
                del self.pending[key]

    async def activate(self, reference: str, until: datetime):
        async with self._lock:
            order = self.orders[reference]
            if self.expires_at or order.status != "confirmed":
                raise ValueError("Cannot activate subscription")
            await self.services.set_access(self.user_id, True)
            order.status = "activated"
            self.expires_at = until

    async def expire(self, now: datetime) -> bool:
        async with self._lock:
            if not self.expires_at:
                return False
            if now < self.expires_at:
                return False
            await self.services.set_access(self.user_id, False)
            self.expires_at = None
            return True
