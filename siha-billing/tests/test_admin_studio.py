"""Content publication, pool controls and 3x-ui template parity."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from api import admin_app, public
from bot import bot
from core.admin_access import FULL, READ_ONLY, Principal
from core.node_profile import Inbound
from panel.imperia_local import LocalNodes
from panel.pool_json import apply_node
from panel.subscription_json import Source, aggregate
from stores import config_files, conn_templates as templates, landing_store


@pytest.mark.asyncio
async def test_content_atomic_publish_roles_and_render(tmp_path, monkeypatch):
    monkeypatch.setattr(config_files, "REPO_ROOT", str(tmp_path))
    actor = AsyncMock(return_value=Principal(1, READ_ONLY))
    monkeypatch.setattr(admin_app, "principal", actor)
    origin = "https://" + admin_app.LOCAL_ADMIN
    endpoint = "/admin/api/v1/content"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=admin_app.app),
        base_url=origin,
        headers={"origin": origin},
    ) as api:
        assert (await api.get(endpoint)).status_code == 403
        assert (await api.post(endpoint, json={})).status_code == 403
        assert not list(tmp_path.iterdir())
        actor.return_value = Principal(2, FULL)
        current = (await api.get(endpoint)).json()
        sections = current["sections"]
        sections["hero"]["title_line1"] = "Тест <img>"
        sections["faq"]["items"] = [dict(question="Срок?", answer="По тарифу")]
        sections["privacy"]["items"][0]["title"] = "Данные"
        sections["bot"].update(
            menu_button="В начало", pay_button="Внести {amount} ₽", support="Добрый день"
        )
        data = dict(sections=sections, revision=current["revision"])
        result = await api.post(endpoint, json=data)
        assert result.status_code == 200 and result.json()["revision"] != data["revision"]
        assert (await api.post(endpoint, json=data)).status_code == 409
        cfg = landing_store.load()
        html = public.render("", [], {}, cfg)
        assert "Тест &lt;img&gt;" in html and "По тарифу" in html and "Добрый день" not in html
        assert "<h2>Данные</h2>" in public.render("privacy", [], {}, cfg)
        assert landing_store.message("support") == "Добрый день"
        buttons = bot._pay_kb("https://checkout.invalid/", 10).inline_keyboard
        assert buttons[0][0].text == "Внести 10.00 ₽" and buttons[1][0].text == "В начало"
        data["revision"] = result.json()["revision"]
        for value in ("Оплатить", "{amount} https://demo.invalid", "{amount} {amount}"):
            sections["bot"]["pay_button"] = value
            assert (await api.post(endpoint, json=data)).status_code == 422
        sections["bot"]["pay_button"] = "Оплата {amount}"
        assert (await api.post(endpoint, json=data)).status_code == 200
        assert (tmp_path / "landing.json.bak").is_file()
        assert landing_store.message("pay_button", amount="10") == "Оплата 10"


def test_template_payload_without_inherited_clients():
    spec = templates.normalize_spec(
        dict(
            protocol="vless",
            port=8080,
            remark="[flag-tag] WS",
            settings='{"clients":[{"email":"retired"}]}',
            clientStats=[{"name": "old"}],
            streamSettings={
                "network": "ws",
                "wsSettings": {"host": "old.invalid"},
                "externalProxy": [{"dest": "old.invalid"}],
            },
            trafficReset="monthly",
            fp_rules=[{"os": "android", "fp": [["chrome", 1]]}],
            client_stream={"network": "ws"},
        )
    )
    result = templates.panel_payload(
        spec, 7, dict(display_name="🇳🇱 Нидерланды", host="new.invalid")
    )
    assert json.loads(result["settings"]) == {"clients": [], "decryption": "none"}
    assert "clientStats" not in result and result["trafficReset"] == "monthly"
    assert result["remark"] == "🇳🇱 NL WS | @tpl7"
    assert json.loads(result["streamSettings"])["externalProxy"] == [
        dict(dest="new.invalid", remark="NL WS")
    ]
    assert "fp_rules" not in result and "client_stream" not in result


@pytest.mark.parametrize(
    "value",
    [
        {"privateKey": "bad"},
        {"tlsSettings": {"certificates": [{"key": ["bad"]}]}},
        {"sockopt": {"dialerProxy": "bad"}},
    ],
)
def test_server_keys_cannot_become_client_overrides(value):
    with pytest.raises(ValueError):
        Inbound(id=1, client_stream=value)
    with pytest.raises(ValueError):
        templates.normalize_spec(dict(protocol="vless", port=443, client_stream=value))


@pytest.mark.parametrize(
    "mode,expected", [("template", "tpl"), ("manual", "own"), ("default", "panel"), ("", "own")]
)
def test_inbound_inheritance_and_no_panel_credentials(mode, expected):
    inbound = Inbound(
        id=1,
        remark="WS | @tpl8",
        network="ws",
        client_stream_mode=mode,
        client_stream={
            "settings": {"id": "foreign"},
            "protocol": "vless",
            "streamSettings": {"network": "ws", "test": "own"},
        },
    )
    settings = {
        "inbounds": [inbound.model_dump()],
        "templates": {"8": {"stream": {"network": "ws", "test": "tpl"}}},
    }
    proxy = {
        "protocol": "vless",
        "settings": {"port": 443, "id": "original"},
        "streamSettings": {"network": "ws", "test": "panel"},
    }
    assert apply_node(proxy, settings) and proxy["streamSettings"]["test"] == expected
    assert proxy["settings"]["id"] == "original"


@pytest.mark.asyncio
async def test_happ_policy_split_and_unavailable_transport():
    src = Source(
        "n1",
        "NL",
        "https://nl.invalid",
        "test",
        uuid4(),
        node_id=1,
        password="demo",
        profile={
            "inbounds": [
                dict(id=1, protocol="vless", network="ws"),
                dict(id=2, protocol="hysteria", network="hysteria"),
            ]
        },
        pool={
            "pool_kind": "server",
            "observatory_interval_happ": "7s",
            "inbound_protocol": "mixed",
            "container_json": {
                "sniffing": {"enabled": True},
                "policy": {"levels": {"0": {"connIdle": 45}}},
            },
            "policy_uplink_only": 10,
        },
    )
    await templates.personalize(None, [src], "Happ/1.0")

    async def profiles():
        return await aggregate([src], transport=LocalNodes().transport([src]))

    _, manual = await profiles()
    assert manual["observatory"]["probeInterval"] == "7s"
    assert manual["policy"]["levels"]["0"] == dict(connIdle=45, uplinkOnly=10)
    assert manual["inbounds"][0]["sniffing"]["enabled"]
    conn = dict(server_id=1, display_name="Игры", conn_type="hysteria", conn_type2="vless-ws")
    src.pool.update(pool_kind="split", connections=[conn], split_primary="udp")
    auto, manual = await profiles()
    assert len(auto["outbounds"]) == 2 and manual["remarks"] == "Игры"
    assert manual["routing"]["rules"][0]["network"] == "udp"
    assert manual["outbounds"][0]["protocol"] == "hysteria"
    assert "observatory" not in manual
    conn["enabled"] = False
    assert await profiles() == []


def test_bridge_only_advertises_linked_exits():
    def proxy():
        return {
            "settings": {"port": 443},
            "protocol": "vless",
            "streamSettings": {"network": "xhttp", "xhttpSettings": {"path": "/exit-2"}},
        }

    profile = {"is_origin": True, "active_exits": [1], "client_host": "ru.invalid"}
    assert not apply_node(proxy(), profile)
    profile["active_exits"].append(2)
    profile["inbounds"] = [
        {"protocol": "vless", "network": "xhttp", "url_params": {"path": "/other"}}
    ]
    target = proxy()
    assert apply_node(target, profile)
    assert target["settings"]["address"] == "ru.invalid"
    assert target["streamSettings"]["xhttpSettings"]["path"] == "/exit-2"


def test_template_keeps_current_node_identity():
    original = dict(
        network="ws",
        security="tls",
        wsSettings={"path": "/current", "headers": {"Host": "new.invalid"}},
        tlsSettings={"serverName": "new.invalid", "alpn": ["h2"]},
    )
    proxy = {"settings": {"port": 443}, "protocol": "vless", "streamSettings": original}
    stream = dict(
        network="ws",
        security="tls",
        wsSettings={"path": "/old"},
        tlsSettings={"serverName": "old.invalid", "fingerprint": "chrome"},
    )
    assert apply_node(
        proxy, {"inbounds": [dict(protocol="vless", network="ws", client_stream=stream)]}
    )
    assert proxy["streamSettings"]["wsSettings"] == original["wsSettings"]
    assert proxy["streamSettings"]["tlsSettings"] == dict(
        serverName="new.invalid", alpn=["h2"], fingerprint="chrome"
    )
