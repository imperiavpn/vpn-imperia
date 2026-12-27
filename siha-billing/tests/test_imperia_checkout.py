import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import imperia
from core.simulation import Simulator, exercise, preview_profile
from stores import payments
from stores.checkout import Checkout, request_invoice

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
    assert not checkout.balance and not checkout.pending
    assert checkout.payment_event(order.reference, AMOUNT, "confirmed")
    with pytest.raises(TimeoutError):
        await checkout.deliver()
    assert len(sim.messages) == 1 and not sim.mailbox
    assert not checkout.payment_event(order.reference, AMOUNT, "confirmed")
    await asyncio.gather(checkout.deliver(), checkout.deliver())
    assert checkout.balance == AMOUNT and not checkout.pending
    assert len(sim.messages) == len(sim.mailbox) == 1
    assert not checkout.payment_event(order.reference, AMOUNT, "canceled")
    assert order.status == "confirmed"


async def test_refused_or_canceled_orders_never_credit():
    sim = Simulator(refuse_payment=True)
    checkout = Checkout(1, sim.adapters())
    with pytest.raises(payments.PaymentError):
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
    assert not checkout.balance and not checkout.pending
    with pytest.raises(ValueError):
        await checkout.activate(AMOUNT, END)
    assert not sim.active
    with pytest.raises(payments.PaymentError):
        await request_invoice(AsyncMock(return_value={}), 1, 100)


async def test_panel_retries_and_expiry_boundary():
    sim = Simulator(fail_once={"panel"})
    checkout = Checkout(1, sim.adapters(), balance=AMOUNT)
    with pytest.raises(TimeoutError):
        await checkout.activate(AMOUNT, END)
    assert checkout.balance == AMOUNT and not sim.active
    await checkout.activate(AMOUNT, END)
    assert not checkout.balance and sim.active == {1}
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
        server = profile["outbounds"][0]["settings"]["vnext"][0]
        assert (server["address"], server["port"]) == (imperia.HOST, 9)
    assert len(sim.records) == 1
    assert services.geodata("geoip.dat") != services.geodata("geosite.dat")
    with pytest.raises(KeyError):
        services.geodata("../geoip.dat")
    with pytest.raises(KeyError):
        services.link("https://outside.invalid")


async def test_invoice_rejects_external_redirect():
    gateway = AsyncMock(return_value={"transactionId": "test", "url": "https://outside.invalid"})
    with pytest.raises(payments.PaymentError):
        await request_invoice(gateway, 1, 100)


async def test_web_order_and_callback_replay_with_stale_pending_row(monkeypatch):
    """Run the actual handlers and SQL-store decision, replacing only I/O."""
    from api import web
    from stores import notifications

    sim = Simulator()
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchval = AsyncMock(return_value=0)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    monkeypatch.setattr(web.app.state, "db", pool, raising=False)
    monkeypatch.setattr(web, "_user_id_from_request", AsyncMock(return_value=1))
    monkeypatch.setattr(web, "_is_user_frozen", AsyncMock(return_value=False))
    monkeypatch.setattr(payments, "create_payment", sim.invoice)
    data = web.PaymentCreate(token="sample", amount=100)
    sim.refuse_payment = True
    assert (await web.api_payment_create(data, MagicMock()))["status"] == "error"
    conn.execute.assert_not_awaited()
    sim.refuse_payment = False
    result = await web.api_payment_create(data, MagicMock())
    assert result == {"status": "ok", "payment_url": imperia.SITE + "/#payment-local-1"}
    sql, uid, _, ref, amount, *_ = conn.execute.await_args.args
    assert "INSERT INTO payments" in sql and sim.invoices[ref] == (uid, amount)

    # Both webhook callers read pending, only the first sees pending under the lock.
    row = dict(id=1, user_id=uid, provider_payment_id=ref, status="pending",
               amount=amount, disputed_at=None)
    conn.fetchrow = AsyncMock(return_value=row)
    status = "pending"

    async def lookup(sql, *args):
        if "SELECT status FROM payments" in sql:
            return status
        if "balance_main" in sql:
            return amount
        return 0

    async def execute(sql, *args):
        nonlocal status
        if "UPDATE payments SET status =" in sql:
            status = args[0]

    conn.fetchval.side_effect = lookup
    conn.execute.side_effect = execute
    credit, receipt = AsyncMock(), AsyncMock()
    monkeypatch.setattr(payments.users_store, "add_balance", credit)
    monkeypatch.setattr(payments.users_store, "apply_topup_referral_rewards", AsyncMock(
        return_value=dict(cpa_topup_granted=False, revshare_amount=0, inviter_id=None)))
    monkeypatch.setattr(notifications, "notify_payment_received", receipt)
    for _ in range(2):
        response = await web._process_payment_callback(
            provider="local", transaction_id=ref, our_status="confirmed",
            amount=amount, payload="", body={})
        assert response.status_code == 200
    assert status == "confirmed"
    credit.assert_awaited_once()
    assert credit.await_args.args[1:3] == (uid, 100)
    receipt.assert_awaited_once_with(uid, amount=amount, new_balance=amount, payment_ref=ref)
