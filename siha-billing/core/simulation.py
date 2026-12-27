"""Local adapters. No transport, secrets, database, or external destinations."""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage

from core import cloudflare, imperia, mail, offline
from panel import xray_json
from stores import payments
from stores.checkout import Checkout, Integrations


def local_link(kind: str) -> str:
    # No arbitrary redirects, links for external apps or subscription secrets.
    return imperia.SITE + {"payment": "/#payment", "support": "/#support",
                           "cabinet": "/#cabinet"}[kind]


def geodata(name: str) -> bytes:
    # Recognisable fixtures, deliberately not deployable geo files.
    return {"geoip.dat": b"IMPERIA:loopback", "geosite.dat": b"IMPERIA:localhost"}[name]


@dataclass
class Simulator:
    invoices: dict[str, tuple[int, float]] = field(default_factory=dict)
    messages: list[tuple[int, str, dict]] = field(default_factory=list)
    mailbox: list[EmailMessage] = field(default_factory=list)
    active: set[int] = field(default_factory=set)
    records: list[dict] = field(default_factory=list)
    refuse_payment: bool = False
    fail_once: set[str] = field(default_factory=set)

    def adapters(self) -> Integrations:
        return Integrations(self.invoice, self.telegram, self.email, self.set_access,
                            self.resolve, geodata, local_link)

    async def invoice(self, *, user_id: int, amount: float, method: dict | None) -> dict:
        if self.refuse_payment or method is not None:
            raise payments.PaymentError("Локальный провайдер отклонил заказ.")
        ref = f"local-{len(self.invoices) + 1}"
        self.invoices[ref] = user_id, amount
        return {"transactionId": ref, "status": "PENDING", "url": local_link("payment") + "-" + ref}

    def _check(self, name: str):
        if name in self.fail_once:
            self.fail_once.remove(name)
            raise TimeoutError(name)

    async def telegram(self, user_id: int, text: str, keyboard: dict):
        self._check("telegram")
        self.messages.append((user_id, text, keyboard))

    async def email(self, user_id: int, subject: str, body: str):
        self._check("email")
        self.mailbox.append(mail.build_message(f"user{user_id}@imperia.invalid", subject, body,
                                               from_addr="billing@imperia.invalid"))

    async def set_access(self, user_id: int, enabled: bool):
        self._check("panel")
        if enabled:
            self.active.add(user_id)
        else:
            self.active.discard(user_id)

    def resolve(self) -> str:
        changes = cloudflare.reconcile_a_records([imperia.HOST], self.records, proxied=False)
        if changes["create"]:
            self.records = [{"id": "local", "content": imperia.HOST, "proxied": False}]
        return self.records[0]["content"]


def preview_profile(services: Integrations) -> dict:
    host = services.resolve()
    if host != imperia.HOST:
        raise ValueError("Non-local preview host")
    # Reserved test UUID and discard port. This profile never reaches a node.
    uri = "vless://00000000-0000-0000-0000-000000000000@127.0.0.1:9?type=tcp&security=none"
    profile = xray_json.build_connection_profile(imperia.SERVICE, uri, "generic")
    if not profile:
        raise ValueError("Cannot render local profile")
    return profile


async def exercise():
    simulator = Simulator()
    services = simulator.adapters()
    account = Checkout(1, services)
    amount = Decimal("100.00")
    invoice = await account.order(amount)
    for _ in range(2):
        account.payment_event(invoice.reference, amount, payments.STATUS_CONFIRMED)
    simulator.fail_once.add("email")
    try:
        await account.deliver()
    except TimeoutError:
        await account.deliver()
    if account.balance != amount or len(simulator.messages) != 1 or len(simulator.mailbox) != 1:
        raise RuntimeError("Unexpected credit or notification count")
    simulator.refuse_payment = True
    try:
        await account.order(amount)
    except payments.PaymentError:
        pass
    else:
        raise RuntimeError("Provider refusal ignored")
    end = datetime(2030, 1, 1, tzinfo=UTC)
    await account.activate(amount, end)
    preview_profile(services)
    for name in ("geoip.dat", "geosite.dat"):
        services.geodata(name)
    if await account.expire(end - timedelta(seconds=1)) or not simulator.active:
        raise RuntimeError("Premature expiry")
    if not await account.expire(end) or await account.expire(end) or simulator.active:
        raise RuntimeError("Expiry failed")
    if offline.denied:
        raise RuntimeError(f"Unexpected outbound attempts: {dict(offline.denied)}")
    print("VPN Imperia: one credit, two receipts, refusal, retry and expiry verified offline.")
