"""Checkout for one account. All I/O is supplied by the caller."""
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from core import imperia
from stores import bypass, notifications, payments


class Gateway(Protocol):
    async def __call__(self, *, user_id: int, amount: float, method: dict | None) -> dict: ...


async def request_invoice(gateway: Gateway, user_id: int, amount: float,
                          method: dict | None = None) -> dict:
    """Shared by the web, bot and local checkout after balance validation."""
    result = await gateway(user_id=user_id, amount=amount, method=method)
    if not result.get("transactionId") or not result.get("url"):
        raise payments.PaymentError("Провайдер не вернул номер или ссылку на оплату.")
    if not result["url"].startswith(imperia.SITE + "/"):
        raise payments.PaymentError("Внешняя ссылка оплаты недоступна на локальном стенде.")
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
    status: str = payments.STATUS_PENDING


@dataclass
class Checkout:
    """In-memory ledger for local exercises. Never shared across processes."""
    user_id: int
    services: Integrations
    balance: Decimal = Decimal(0)
    orders: dict[str, Order] = field(default_factory=dict)
    expires_at: datetime | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    # Keep failed effects pending. Completed deliveries won't be replayed.
    pending: dict[tuple[str, str], Callable[[], Awaitable[None]]] = field(default_factory=dict)

    async def order(self, amount: Decimal) -> Order:
        if not amount.is_finite() or amount <= 0 or amount > 100000 or amount != round(amount, 2):
            raise ValueError("Invalid order amount")
        ok, reason = payments.validate_topup(float(amount), float(self.balance))
        if not ok:
            raise ValueError(reason)
        invoice = await request_invoice(self.services.invoice, self.user_id, float(amount))
        ref = invoice["transactionId"]
        if ref in self.orders:
            raise ValueError("Duplicate invoice")
        order = Order(ref, amount, invoice["url"])
        self.orders[ref] = order
        return order

    def payment_event(self, ref: str, amount: Decimal, status: str) -> bool:
        """No await between checking the order, booking credit and queueing receipts."""
        order = self.orders[ref]
        if order.amount != amount:
            raise ValueError("Incorrect payment amount")
        if order.status != payments.STATUS_PENDING:
            return False
        if status == payments.STATUS_CANCELED:
            order.status = status
            return False
        if not payments.credits_balance(order.status, status):
            return False
        text, subject, body = notifications.payment_receipt(amount, self.balance + amount)
        keyboard = {"inline_keyboard": [
            [{"text": "Личный кабинет", "url": self.services.link("cabinet")}],
            [{"text": "Поддержка", "url": self.services.link("support")}],
        ]}
        order.status = status
        self.balance += amount
        self.pending[ref, "telegram"] = lambda: self.services.telegram(self.user_id, text, keyboard)
        self.pending[ref, "email"] = lambda: self.services.email(self.user_id, subject, body)
        return True

    async def deliver(self):
        async with self._lock:
            for key in list(self.pending):
                await self.pending[key]()
                del self.pending[key]

    async def activate(self, price: Decimal, until: datetime):
        async with self._lock:
            if self.expires_at or price <= 0 or price > self.balance:
                raise ValueError("Cannot activate subscription")
            await self.services.set_access(self.user_id, True)
            self.balance -= price
            self.expires_at = until

    async def expire(self, now: datetime) -> bool:
        async with self._lock:
            if not self.expires_at:
                return False
            action, _ = bypass.monthly_renewal_decision(
                now, self.expires_at, auto_renew=False, price=None, balance=self.balance)
            if action != "expire":
                return False
            await self.services.set_access(self.user_id, False)
            self.expires_at = None
            return True
