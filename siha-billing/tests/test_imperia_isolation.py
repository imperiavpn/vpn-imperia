"""Verify the actual artifacts leaving the offline application boundaries."""
import asyncio
import base64
import csv
import io
import json
import re
import smtplib
import socket
import subprocess
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from unittest.mock import AsyncMock, MagicMock

import aiosmtplib
import asyncssh
import httpx
import pytest
import qrcode
from PIL import Image, ImageOps
from qrcode import base, util

import check_package
from api import web
from api.admin import dashboard, users
from bot import bot, support_bot
from core import imperia, offline
from core.simulation import Simulator, local_link, preview_profile
from panel import xray_json
from stores import notifications
from stores.checkout import Checkout
from workers import arq_worker


def decode_fixture(png):
    """Read our pristine byte-mode QR PNGs. No camera, ECC recovery or network service."""
    image = Image.open(io.BytesIO(png)).convert("L")
    left, top, right, bottom = ImageOps.invert(image).getbbox()
    # The first finder pattern is seven modules wide.
    scale = next(x for x in range(right - left) if image.getpixel((left + x, top))) // 7
    size = (right - left) // scale
    assert size * scale == bottom - top == right - left
    version = (size - 17) // 4
    matrix = [[image.getpixel((left + x * scale, top + y * scale)) == 0
               for x in range(size)] for y in range(size)]
    positions = [*range(6), 7, 8, *range(size - 7, size)]
    fmt = sum(matrix[r][8] << i for i, r in enumerate(positions))
    code, = [v for v in range(32) if util.BCH_type_info(v) == fmt]
    level, mask = divmod(code, 8)
    # Reuse qrcode's reserved-cell layout and block tables, never the input payload.
    layout = qrcode.QRCode(version=version, error_correction=level)
    layout.map_data = lambda *_: None
    layout.makeImpl(True, mask)
    unmask = util.mask_func(mask)
    bits = []
    for pair, column in enumerate(range(size - 1, 0, -2)):
        col = column if column > 6 else column - 1
        rows = range(size) if pair % 2 else reversed(range(size))
        for row in rows:
            for x in (col, col - 1):
                if layout.modules[row][x] is None:
                    bits.append("1" if matrix[row][x] ^ unmask(row, x) else "0")
    counts = [block.data_count for block in base.rs_blocks(version, level)]
    blocks = [[] for _ in counts]
    stream = iter(bits)
    for i in range(max(counts)):
        for block, count in zip(blocks, counts, strict=True):
            if i < count:
                block.extend(next(stream) for _ in range(8))
    data = "".join("".join(block) for block in blocks)
    assert data[:4] == "0100" and version < 10
    length = int(data[4:12], 2)
    assert data[12 + length * 8:16 + length * 8] == "0000"
    return bytes(int(data[i:i+8], 2) for i in range(12, 12 + length * 8, 8)).decode()


def check_artifact(text):
    check_package.check_text("rendered", text)
    for dest in re.findall(r'[\w+.-]+://[^\s"<>]+', text):
        assert dest == imperia.SITE or dest.startswith(imperia.SITE + "/")
    assert set(re.findall(r"\b(?:\d+\.){3}\d+\b", text)) <= {imperia.HOST}


def test_decoded_bot_and_web_qr():
    link = local_link("cabinet")
    web_png = base64.b64decode(web._qr_data_uri(link).split(",", 1)[1], validate=True)
    for png in (bot._make_qr_png(link), web_png):
        actual = decode_fixture(png)
        assert actual == imperia.SITE + "/#cabinet"
        check_artifact(actual)


@pytest.mark.asyncio
async def test_receipt_mime_and_bot_buttons(monkeypatch):
    sim = Simulator()
    account = Checkout(1, sim.adapters())
    order = await account.order(Decimal("100"))
    account.payment_event(order.reference, order.amount, "confirmed")
    await account.deliver()
    msg = BytesParser(policy=policy.default).parsebytes(sim.mailbox[0].as_bytes())
    assert msg["From"].addresses[0].addr_spec == "billing@imperia.invalid"
    assert msg["To"].addresses[0].addr_spec == "user1@imperia.invalid"
    assert imperia.SITE in msg.get_content()
    check_artifact(str(msg["Subject"]) + "\n" + msg.get_content())
    assert support_bot._support_open_kb() is None
    monkeypatch.setattr(support_bot.config, "SUPPORT_URL", local_link("support"))
    buttons = bot._pay_kb(order.url, 100).model_dump(exclude_none=True)
    assert buttons["inline_keyboard"][0][0]["url"] == imperia.SITE + "/#payment-local-1"
    assert sim.messages[0][2]["inline_keyboard"][-1][0]["url"] == local_link("support")
    activation = notifications.pending_activation_keyboard("sample", local_link("support"))
    check_artifact(json.dumps([buttons, activation, sim.messages, support_bot._support_open_kb()]))


@pytest.mark.asyncio
async def test_csv_exports(monkeypatch):
    req = MagicMock()
    for module in (users, dashboard):
        monkeypatch.setattr(module, "_is_authed", lambda request: True)
    row = dict(user_id=1, email="user1@imperia.invalid", balance_main=100, balance_bonus=0,
               balance=100, topup_total=100, topup_count=1, topup_streak=1,
               device_count=0, created="2030-01-01")
    telemetry = dict(ts=row["created"], sub_id="sample", ip=imperia.HOST,
                     url=local_link("cabinet"))
    monkeypatch.setattr(users.users_store, "export_users", AsyncMock(return_value=[row]))
    monkeypatch.setattr(dashboard.telemetry_store, "export_rows", AsyncMock(return_value=[telemetry]))
    for export, expected in ((users.api_users_export, row["email"]),
                             (dashboard.api_telemetry_export, telemetry["url"])):
        response = await export(req)
        text = response.body.decode("utf-8-sig")
        header, data = list(csv.reader(io.StringIO(text), delimiter=";"))
        assert len(data) == len(header) and expected in data
        assert "filename=vpn_imperia_" in response.headers["content-disposition"]
        check_artifact(text)


def test_xray_artifacts():
    one = preview_profile(Simulator().adapters())
    uri = "vless://00000000-0000-0000-0000-000000000000@127.0.0.1:9?type=tcp&security=none"
    for profile in [one, xray_json.build_profile(imperia.SERVICE, [uri], "generic")]:
        assert profile and profile["dns"]["servers"] == [imperia.HOST]
        check_artifact(json.dumps(profile))


@pytest.mark.asyncio
async def test_only_permitted_worker_jobs_run():
    settings = arq_worker.WorkerSettings
    assert settings.functions == [arq_worker.health_check]
    assert [job.coroutine for job in settings.cron_jobs] == [arq_worker.maintain_devices]
    for job in settings.functions:
        results = await asyncio.gather(job({}), job({}))
        assert all(result["ok"] for result in results)
        check_artifact(json.dumps(results))


@pytest.mark.asyncio
async def test_interception_controls(expected_denials):
    assert not offline.storage_allowed()
    expected_denials.update({"http": 2, "smtp": 2, "ssh": 1, "socket.connect": 1,
                             "socket.gethostbyname": 1, "subprocess.Popen": 1})
    with pytest.raises(PermissionError):
        httpx.get("https://outside.invalid")
    async with httpx.AsyncClient() as client:
        with pytest.raises(PermissionError):
            await client.post("https://outside.invalid")
    with pytest.raises(PermissionError):
        asyncssh.connect("outside.invalid")
    with pytest.raises(PermissionError):
        smtplib.SMTP(local_hostname="localhost").connect("outside.invalid")
    with pytest.raises(PermissionError):
        await aiosmtplib.SMTP(hostname="outside.invalid").connect()
    with pytest.raises(PermissionError):
        socket.gethostbyname("outside.invalid")
    with socket.socket() as sock, pytest.raises(PermissionError):
        sock.connect((imperia.HOST, imperia.PG_PORT))
    with pytest.raises(PermissionError):
        subprocess.run(["imperia-blocked-test"], check=True)


@pytest.mark.asyncio
async def test_simulation_never_enables_public_side_effects():
    assert not web.config.HAPP_CRYPTO_API_URL
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                 base_url=imperia.SITE) as client:
        for path in ("/sub/sample", "/geo/geoip.dat", "/connect/sample"):
            assert (await client.get(path)).status_code == 403
        for path in ("/api/payment/create", "/api/payment/webhook/platega"):
            assert (await client.post(path)).status_code == 403
