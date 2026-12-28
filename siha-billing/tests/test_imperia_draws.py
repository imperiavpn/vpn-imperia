"""Draw policy, participation, private access and a full-size broadcast rehearsal."""
import csv
from base64 import b64decode
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import httpx
import pytest

from core import auth, imperia
from core.draw_export import EXCEL_ROWS, Batch, export_pair, tickets
from core.draws import Policy, normalize_phone
from core.subscriptions import Order, Tariff, Tier, TrialSettings
from stores import draws

NOW = datetime(2030, 1, 1, tzinfo=UTC)
ORDER = Order(uuid4(), 11, "trial", 1, 3, 1, 1000, 1000, NOW, NOW + timedelta(minutes=15), base_tickets=1)


@pytest.mark.parametrize("count", [0, 1, 3, 6, 12, 12345])
def test_ticket_count_is_explicit_and_independent_of_days(count):
    trial = TrialSettings(True, 3, 1000, count)
    plan = Tariff("3 дня", 3, (Tier(1, 1000),), count)
    assert trial.base_tickets == plan.base_tickets == count
    for op in ("trial", "purchase", "renew"):
        order = replace(ORDER, operation=op, base_tickets=count)
        assert Policy().award(order, 34500) == (count, 0, 34500)
        assert Policy(True).award(order, 34500) == (count, 1, 500)
        assert Policy(True).award(replace(order, due_kopecks=0), 0) == (count, 0, 0)


@pytest.mark.parametrize("bad", [True, -1, 2**31, "1", 1.1, None])
def test_ticket_validation(bad):
    with pytest.raises(ValueError):
        TrialSettings(base_tickets=bad)
    with pytest.raises(ValueError):
        Tariff("Тест", 90, (Tier(2, 1),), bad)


@pytest.mark.parametrize("args", [(1,), (True, 0), (False, None), (True, False), (True, 2**53)])
def test_bad_policy(args):
    with pytest.raises(ValueError):
        Policy(*args)


def test_tier_upgrade_only_real_money():
    order = replace(ORDER, operation="upgrade", base_tickets=0, due_kopecks=100_000,
                    discount_kopecks=9000, referral_kopecks=21_001)
    assert Policy(True).award(order, 0) == (0, 1, 34999)
    assert Policy(True).award(order, 1) == (0, 2, 0)


@pytest.mark.parametrize("bad", [None, 1234567, "", "123456", "1"*16, "111=222222", "+7+1111111",
                                 "=1+1234567", "+1234567\n", "１２３４５６７", "@12345678", "1;2345678"])
def test_phone_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        normalize_phone(bad)


def test_broadcast_72000():
    batches = (Batch(17, 1, "+00000000001"), Batch(9, 35999, "00000000002"),
               Batch(27, 31999, "+00000000003"), Batch(88, 4001, "00000000004"))
    assert len({identity for _, identity, _ in tickets(batches)}) == 72000
    text, binary = export_pair(batches)
    rows = list(csv.reader(StringIO(text.decode("utf-8-sig")), delimiter=";"))
    assert len(rows) == 72000
    assert rows[0] == ["1", "+00000000001"]
    assert rows[35999] == ["36000", "00000000002"]
    assert rows[-1] == ["72000", "00000000004"]
    with ZipFile(BytesIO(binary)) as book:
        assert book.testzip() is None
        for path in book.namelist():
            if "sheet1.xml" not in path:
                ET.fromstring(book.read(path))
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        assert workbook.find(".//{*}sheet").get("name") == "Эфир"
        with book.open("xl/worksheets/sheet1.xml") as sheet:
            n = 0
            for _, row in ET.iterparse(sheet):
                if row.tag.endswith("}row"):
                    n += 1
                    assert row.get("r") == str(n)
                    assert row[0].get("r") == f"A{n}" and row[1].get("r") == f"B{n}"
                    assert row[1].get("t") == "inlineStr"
                    assert [row[0][0].text, row[1][0][0].text] == rows[n - 1]
                    assert row[0][0].text == str(n)
                    row.clear()
            assert n == 72000


def test_export_guards():
    with pytest.raises(ValueError):
        export_pair((Batch(1, EXCEL_ROWS + 1, "00000000000"),))
    for value in ("", "12345678<", "=0000000001", "111111;222"):
        with pytest.raises(ValueError):
            Batch(1, 1, value)


@pytest.mark.asyncio
async def test_profile_signed_session_only_and_csrf(monkeypatch):
    from api import web

    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.fetchrow = AsyncMock(side_effect=[{"tg_id": None}, {}])
    monkeypatch.setattr(web.app.state, "db", pool, raising=False)
    monkeypatch.setattr(draws, "save_phone", AsyncMock())
    monkeypatch.setattr(draws, "profile", AsyncMock(return_value={"code": "TEST", "phone": None, "tickets": 2}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url="https://" + imperia.HOST) as client:
        for path in ("/draw", "/api/draw"):
            assert (await client.get(path)).status_code == 401
        monkeypatch.setattr(auth, "read_session", AsyncMock(return_value=123))
        assert (await client.get("/draw")).status_code == 200
        data = {"phone": "+00000000001"}
        assert (await client.post("/api/draw", json=data)).status_code == 403
        token = (await client.get("/api/csrf")).json()["token"]
        client.headers.update({"X-CSRF-Token": token})
        assert (await client.post("/api/draw", json=dict(data, user_id=999))).status_code == 422
        draws.save_phone.assert_not_awaited()
        res = await client.post("/api/draw", json=data)
        assert res.status_code == 200 and "no-store" in res.headers["cache-control"]
        draws.save_phone.assert_awaited_once_with(pool.acquire.return_value.__aenter__.return_value,
                                                 123, data["phone"])
        draws.profile.assert_awaited_once_with(conn, 123)


@pytest.mark.asyncio
async def test_admin_session_and_support(monkeypatch):
    from api import admin_app

    pool = MagicMock()
    conn = pool.acquire.return_value.__aenter__.return_value
    conn.transaction = MagicMock()
    conn.fetchval = AsyncMock(return_value=True)
    pool.fetchval = AsyncMock(return_value=True)
    monkeypatch.setattr(admin_app.app.state, "db", pool, raising=False)
    monkeypatch.setattr(draws, "save_phone", AsyncMock())
    monkeypatch.setattr(draws, "snapshot", AsyncMock(return_value=(Batch(1, 1, "+00000000001"),)))
    monkeypatch.setattr(draws, "remind", AsyncMock(return_value={"sent": 1, "failed": 0}))
    origin = f"http://{imperia.HOST}:{imperia.WEB_PORT + 1}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin_app.app),
                                 base_url=origin + "/admin/api/config/", headers={"Origin": origin}) as client:
        paths = ["tariff-tickets", "draw-export", "draw-phone", "draw-remind"]
        for path in paths:
            assert (await client.post(path, json={})).status_code == 401
        assert (await client.get("tariff-tickets")).status_code == 401
        from api.admin import _common
        client.cookies.set(_common.COOKIE_NAME, _common._session_token("127.0.0.1"))
        for path in paths:
            assert (await client.post(path, json={}, headers={"Origin": "https://other.invalid"})).status_code == 403
            assert (await client.post(path, json={})).status_code == 422
        assert (await client.post("tariff-tickets", json={"id": "1", "base_tickets": False})).status_code == 422
        assert (await client.post("tariff-tickets", json={"id": "1", "base_tickets": 0})).status_code == 200
        data = {"user_id": "12", "case": "101", "phone": "00000000001"}
        assert (await client.post("draw-phone", json=data)).status_code == 200
        draws.save_phone.assert_awaited_once_with(conn, 12, "00000000001", support_case=101)
        res = await client.post("draw-export", json={"code": "test"})
        assert "no-store" in res.headers["cache-control"]
        draws.snapshot.assert_awaited_once_with(pool, "TEST")
        assert b64decode(res.json()["csv"]).decode("utf-8-sig") == "1;+00000000001\r\n"
        assert b64decode(res.json()["xlsx"]).startswith(b"PK")
        assert (await client.post("draw-remind", json={"code": "test"})).json()["simulated"] is True
