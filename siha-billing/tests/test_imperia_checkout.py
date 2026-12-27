import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from core import imperia
from core.simulation import Simulator, exercise, preview_profile
from stores.checkout import Checkout, request_invoice, PaymentError

AMOUNT = Decimal("100.00")
END = datetime(2030, 1, 1, tzinfo=UTC)
pytestmark = pytest.mark.asyncio


async def test_offline_exercise():
    await exercise()


async def test_payment_replay_and_partial_delivery():
    sim = Simulator(fail_once={"email"})
    checkout = Checkout(1, sim.adapters())
    order = await checkout.order(AMOUNT)
    assert sim.invoices == {order.reference: (1, 100)}
    with pytest.raises(ValueError):
        checkout.payment_event(order.reference, Decimal("99"), "confirmed")
    with pytest.raises(KeyError):
        checkout.payment_event("unknown", AMOUNT, "confirmed")
    assert not checkout.payment_event(order.reference, AMOUNT, "pending")
    assert order.status != "confirmed" and not checkout.pending
    assert checkout.payment_event(order.reference, AMOUNT, "confirmed")
    with pytest.raises(TimeoutError):
        await checkout.deliver()
    assert len(sim.messages) == 1 and not sim.mailbox
    assert not checkout.payment_event(order.reference, AMOUNT, "confirmed")
    await asyncio.gather(checkout.deliver(), checkout.deliver())
    assert order.status == "confirmed" and not checkout.pending
    assert len(sim.messages) == len(sim.mailbox) == 1
    assert not checkout.payment_event(order.reference, AMOUNT, "canceled")
    assert order.status == "confirmed"


async def test_refused_or_canceled_orders_never_activate():
    sim = Simulator(refuse_payment=True)
    checkout = Checkout(1, sim.adapters())
    with pytest.raises(PaymentError):
        await checkout.order(AMOUNT)
    assert not checkout.orders and not sim.invoices
    sim.refuse_payment = False
    for amount in ("-10", "0", "NaN", "Infinity", "99.001", "100001"):
        with pytest.raises(ValueError):
            await checkout.order(Decimal(amount))
    assert not sim.invoices
    order = await checkout.order(AMOUNT)
    assert not checkout.payment_event(order.reference, AMOUNT, "canceled")
    assert not checkout.payment_event(order.reference, AMOUNT, "confirmed")
    assert order.status != "confirmed" and not checkout.pending
    with pytest.raises(ValueError):
        await checkout.activate(order.reference, END)
    assert not sim.active
    with pytest.raises(PaymentError):
        await request_invoice(AsyncMock(return_value={}), 1, 100)


async def test_panel_retries_and_expiry_boundary():
    sim = Simulator(fail_once={"panel"})
    checkout = Checkout(1, sim.adapters())
    order = await checkout.order(AMOUNT)
    assert checkout.payment_event(order.reference, AMOUNT, "confirmed")
    with pytest.raises(TimeoutError):
        await checkout.activate(order.reference, END)
    assert order.status == "confirmed" and not sim.active
    await checkout.activate(order.reference, END)
    assert order.status == "activated" and sim.active == {1}
    assert not await checkout.expire(END - timedelta(microseconds=1))
    sim.fail_once.add("panel")
    with pytest.raises(TimeoutError):
        await checkout.expire(END)
    assert checkout.expires_at == END and sim.active == {1}
    assert await asyncio.gather(checkout.expire(END), checkout.expire(END)) == [True, False]
    assert not sim.active and not checkout.expires_at


async def test_synthetic_destinations_only():
    sim = Simulator()
    services = sim.adapters()
    for _ in range(2):
        profile = preview_profile(services)
        assert profile["dns"]["servers"] == [imperia.HOST]
        assert profile["outbounds"][0]["protocol"] == "blackhole"
    assert len(sim.records) == 1
    assert services.geodata("geoip.dat") != services.geodata("geosite.dat")
    with pytest.raises(KeyError):
        services.geodata("../geoip.dat")
    with pytest.raises(KeyError):
        services.link("https://outside.invalid")


async def test_invoice_rejects_external_redirect():
    gateway = AsyncMock(return_value={"transactionId": "test", "url": "https://outside.invalid"})
    with pytest.raises(PaymentError):
        await request_invoice(gateway, 1, 100)
