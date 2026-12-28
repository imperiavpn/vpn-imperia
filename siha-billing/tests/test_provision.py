"""Fresh VPS enrollment is bound to the initial host. No real SSH or network in this suite."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from api import admin_app
from api.admin.provision import ADMIN, Join, Issue, authorize, current, issue, tickets
from core.admin_access import Principal, READ_ONLY
from stores import provision

SITE = "https://test.klac.website"
MASTER = "192.0.2.1"
# Only parsed. Isolated pytest has no DNS, TCP or SSH access.
HOST = "192.0.0.9"


def key():
    return (
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode()
    )


def join():
    return Join(pin=key(), arch="amd64", port=22, nonce="1" * 64)


def test_claim_pins_peer_retry_and_rejects_reuse():
    token = "sample"
    ticket = dict(digest=hashlib.sha256(token.encode()).hexdigest(), state="new")
    data = join()
    with pytest.raises(PermissionError):
        authorize(ticket, token, HOST, data, MASTER, "finish")
    authorize(ticket, token, HOST, data, MASTER, "claim")
    assert data.nonce not in json.dumps(ticket)
    authorize(ticket, token, HOST, data, MASTER, "archive")
    for delta in [{"nonce": "0" * 64}, {"pin": key()}, {"port": 2222}, {"arch": "arm64"}]:
        with pytest.raises(PermissionError):
            authorize(ticket, token, HOST, data.model_copy(update=delta), MASTER, "claim")
    with pytest.raises(PermissionError):
        authorize(ticket, "other", HOST, data, MASTER, "finish")
    with pytest.raises(PermissionError):
        authorize(ticket, token, "192.0.0.10", data, MASTER, "finish")
    ticket.update(state="done")
    with pytest.raises(PermissionError):
        authorize(ticket, token, HOST, data, MASTER, "finish")
    assert (
        current({"settings": json.dumps(dict(state="claimed", expires="2000-01-01T00:00:00Z"))})[
            "state"
        ]
        == "expired"
    )


@pytest.mark.parametrize(
    "target", ["127.0.0.1", "169.254.169.254", "10.0.1.1", "224.0.0.1", HOST, "local.invalid"]
)
def test_internal_and_master_addresses_rejected(target):
    with pytest.raises(ValueError):
        provision.check_peer(target, key(), HOST)


@pytest.mark.asyncio
async def test_bootstrap_offer_is_one_time_and_never_part_of_list():
    db = AsyncMock()
    op = provision.Operator(MASTER, key(), "a" * 64)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db, node_operator=op)))
    offer = await issue(req, Issue(action="create", label="Origin", country="NL", role="origin"))
    line = offer["command"]
    assert "\n" not in line and SITE + "/node/v1/bootstrap.sh" in line
    token = line.split('<<< "')[1][:-1]
    assert token.startswith(offer["name"] + ".") and token not in line.split("<<<")[0]
    stored = db.execute.await_args.args[-1]
    assert token not in stored
    db.fetch.side_effect = [[], [{"name": offer["name"], "settings": stored}]]
    result = await tickets(req)
    assert result["public_key"] == op.public_key and result["items"][0]["role"] == "origin"
    assert "digest" not in json.dumps(result) and token not in json.dumps(result)
    assert (
        await issue(req, Issue(action="create", label="Back", country="NL", role="back"))
    ).status_code == 422


@pytest.mark.asyncio
async def test_private_controls_and_no_browser_callback(monkeypatch):
    monkeypatch.setattr(admin_app, "principal", AsyncMock(return_value=Principal(3, READ_ONLY)))
    async with httpx.AsyncClient(
        base_url=SITE, transport=httpx.ASGITransport(app=admin_app.app)
    ) as api:
        for method in ["GET", "POST"]:
            assert (await api.request(method, ADMIN, headers={"Origin": SITE})).status_code == 403
        for path in ["/node/v1/claim", "/node/v1/archive", "/node/v1/finish", "/node/v1/receipt"]:
            assert (await api.post(path, json={}, headers={"Origin": SITE})).status_code == 403
            assert (await api.get(path)).status_code == 403


def test_installer_is_independent_and_pinned():
    base = Path(__file__).resolve().parents[2] / "node-agent"
    installer = (base / "bootstrap.sh").read_text(encoding="utf-8")
    assert installer.count("@@PUBLIC_KEY@@") == 1
    assert "subJsonAlwaysArray='true'" in installer and "subJsonPath='/json/'" in installer
    assert "subListen='127.0.0.1'" in installer and "sha256sum -c" in installer
    assert "StrictHostKeyChecking=no" not in installer
    assert "Authorization: Bearer" in installer and "$site/$1" in installer
    assert "load_pem_public_key" in installer
    for p in base.rglob("*"):
        if p.suffix in {".sh", ".py"}:
            text = p.read_text(encoding="utf-8").lower()
            assert not any(v in text for v in ("siha", "appaz", "vpn-billing", "github.com/"))
