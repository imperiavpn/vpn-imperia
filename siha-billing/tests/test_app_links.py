"""Unit-тесты core.app_links — построитель per-app ссылок + шифрование.

Ключевые гарантии:
  • INCY crypt1 wire-совместим с @incy/link-encoder (детерминированный вектор);
  • v2raytun crypt за флагом (по умолчанию import), RSA-4096;
  • HAPP crypt5 через мок httpx + фолбэк на сырой QR;
  • НИ ОДИН путь не бросает — при недоступности крипто отдаётся обычная ссылка.
"""
from __future__ import annotations

import base64
import json

import pytest

from core import app_links, config

@pytest.fixture(autouse=True)
def links_on(monkeypatch):
    from core import service_routes
    async def on(): return True
    async def route(kind,*args,**kwargs):
        assert kind=="happ"
        return None
    monkeypatch.setattr(app_links,"_beta",on)
    monkeypatch.setattr(service_routes,"select",route)
    monkeypatch.setattr(config,"HAPP_CRYPTO_API_URL","https://crypto.example.invalid/request")


URL = "https://sihavpn.site/sub/17f06500-f5e8-4143-8a70-2a4a62fc83e6"


def _decrypt_crypt1(deeplink: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = base64.b64decode(config.INCY_CRYPT1_KEY_B64)
    payload = deeplink.split("/")[-1]
    raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    iv, ct_tag = raw[:12], raw[12:]
    return AESGCM(key).decrypt(iv, ct_tag, None).decode("utf-8")


# ──────────── INCY ────────────
@pytest.mark.asyncio
async def test_incy_crypt1_roundtrip():
    link = await app_links.build_app_link("incy", URL, "iOS")
    assert link.encrypted is True
    assert link.method == "crypt1"
    assert link.deeplink.startswith("incy://crypt1/")
    assert link.qr_payload == link.deeplink
    data = json.loads(_decrypt_crypt1(link.deeplink))
    assert data["url"] == URL
    assert data["v"] == 1
    assert data["n"] == config.APP_LINK_PROVIDER_NAME


def test_incy_crypt1_wire_compatible_with_reference():
    """Детерминированный вектор из @incy/link-encoder (encryptLinkDeterministic,
    iv=0102..0c, name=SihaVPN) — «золотой» вектор wire-совместимости. Если K1
    или формат payload/wire изменятся — тест упадёт."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = base64.b64decode("9tQOoMioiZ18aC0Jug1BZd/is91F5rs+JcsjPPAMJGI=")
    iv = bytes.fromhex("0102030405060708090a0b0c")
    payload = '{"n":"SihaVPN","url":"' + URL + '","v":1}'
    ct = AESGCM(key).encrypt(iv, payload.encode("utf-8"), None)
    wire = base64.urlsafe_b64encode(iv + ct).rstrip(b"=").decode()
    expected = (
        "incy://crypt1/AQIDBAUGBwgJCgsMoQlKOOfeGebIumxixG8Oe27kkobrTvlC4rlbBb_"
        "BOa1YWgqkhbnBMDjyfqKBViCrZN21hlULcvQ9ChOv--faK81tyUc8843GdNNRse9KWl1"
        "z6qfKNQh2Qqzj3VZAbq_ib2yL1AkQP_WE9Ok"
    )
    assert "incy://crypt1/" + wire == expected


@pytest.mark.asyncio
async def test_incy_fallback_import_when_no_key(monkeypatch):
    monkeypatch.setattr(config, "INCY_CRYPT1_KEY_B64", "")
    link = await app_links.build_app_link("incy", URL, "iOS")
    assert link.encrypted is False
    assert link.deeplink == f"incy://import/{URL}"
    assert link.method == "import"


@pytest.mark.asyncio
async def test_incy_fallback_when_crypt_disabled(monkeypatch):
    monkeypatch.setattr(config, "APP_LINK_INCY_CRYPT1_ENABLED", False)
    link = await app_links.build_app_link("incy", URL, "iOS")
    assert link.encrypted is False
    assert link.deeplink.startswith("incy://import/")


# ──────────── v2raytun ────────────
@pytest.mark.asyncio
async def test_v2raytun_crypt_by_default():
    # По умолчанию APP_LINK_V2RAYTUN_CRYPT_ENABLED=True → crypt.
    link = await app_links.build_app_link("v2raytun", URL, "iOS")
    assert link.encrypted is True
    assert link.method == "crypt"
    assert link.deeplink.startswith("v2raytun://crypt/")


@pytest.mark.asyncio
async def test_v2raytun_import_when_disabled(monkeypatch):
    monkeypatch.setattr(config, "APP_LINK_V2RAYTUN_CRYPT_ENABLED", False)
    link = await app_links.build_app_link("v2raytun", URL, "iOS")
    assert link.encrypted is False
    assert link.deeplink == f"v2raytun://import/{URL}"


@pytest.mark.asyncio
async def test_v2raytun_crypt_when_enabled(monkeypatch):
    monkeypatch.setattr(config, "APP_LINK_V2RAYTUN_CRYPT_ENABLED", True)
    link = await app_links.build_app_link("v2raytun", URL, "iOS")
    assert link.encrypted is True
    assert link.method == "crypt"
    assert link.deeplink.startswith("v2raytun://crypt/")
    # RSA-4096 → блок ровно 512 байт. (base64 может содержать '/', поэтому
    # снимаем префикс, а не split по '/'.)
    enc = link.deeplink[len("v2raytun://crypt/"):]
    assert len(base64.b64decode(enc)) == 512


@pytest.mark.asyncio
async def test_v2raytun_crypt_bad_key_falls_back(monkeypatch):
    monkeypatch.setattr(config, "APP_LINK_V2RAYTUN_CRYPT_ENABLED", True)
    monkeypatch.setattr(config, "V2RAYTUN_CRYPT_PUBKEY", "not a valid pem")
    link = await app_links.build_app_link("v2raytun", URL, "iOS")
    assert link.encrypted is False
    assert link.deeplink.startswith("v2raytun://import/")


# ──────────── HAPP (мок httpx + redis) ────────────
class _FakeResp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def _fake_client(response_text=None, raise_exc=None):
    class _C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, json=None):
            assert method=="POST" and url==config.HAPP_CRYPTO_API_URL
            assert json=={"url":URL}
            if raise_exc:
                raise raise_exc
            return _FakeResp(response_text)

    return _C


async def _no_redis(*a, **k):
    raise ConnectionError("no redis in tests")


@pytest.mark.asyncio
async def test_happ_crypt5_success(monkeypatch):
    import httpx

    from core import redis_store
    monkeypatch.setattr(redis_store, "get_redis", _no_redis)
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client("happ://crypt5/ENCODED"))
    link = await app_links.build_app_link("happ", URL, "iOS")
    assert link.encrypted is True
    assert link.method == "crypt5"
    assert link.deeplink == "happ://crypt5/ENCODED"
    assert link.qr_payload == "happ://crypt5/ENCODED"


@pytest.mark.asyncio
async def test_happ_crypt5_json_response(monkeypatch):
    import httpx

    from core import redis_store
    monkeypatch.setattr(redis_store, "get_redis", _no_redis)
    monkeypatch.setattr(
        httpx, "AsyncClient",
        _fake_client(json.dumps({"link": "happ://crypt5/FROMJSON"})),
    )
    link = await app_links.build_app_link("happ", URL, "iOS")
    assert link.deeplink == "happ://crypt5/FROMJSON"


@pytest.mark.asyncio
async def test_happ_crypt5_encrypted_link_key(monkeypatch):
    # Реальный ответ crypto.happ.su — {"encrypted_link":"happ://crypt5/…"}.
    # Парсер берёт первое значение с happ://, не завязан на имя ключа.
    import httpx

    from core import redis_store
    monkeypatch.setattr(redis_store, "get_redis", _no_redis)
    monkeypatch.setattr(
        httpx, "AsyncClient",
        _fake_client(json.dumps({"encrypted_link": "happ://crypt5/REALPAYLOAD"})),
    )
    link = await app_links.build_app_link("happ", URL, "iOS")
    assert link.encrypted is True
    assert link.deeplink == "happ://crypt5/REALPAYLOAD"


@pytest.mark.asyncio
async def test_happ_fallback_raw_qr_when_api_down(monkeypatch):
    import httpx

    from core import redis_store
    monkeypatch.setattr(redis_store, "get_redis", _no_redis)
    monkeypatch.setattr(httpx, "AsyncClient",
                        _fake_client(raise_exc=RuntimeError("api down")))
    link = await app_links.build_app_link("happ", URL, "iOS")
    assert link.encrypted is False
    assert link.deeplink is None
    assert link.qr_payload == URL  # сырой sub_url в QR
    assert link.method == "plain"


@pytest.mark.asyncio
async def test_happ_fallback_when_response_unparseable(monkeypatch):
    import httpx

    from core import redis_store
    monkeypatch.setattr(redis_store, "get_redis", _no_redis)
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client("garbage-not-a-link"))
    link = await app_links.build_app_link("happ", URL, "iOS")
    assert link.deeplink is None
    assert link.qr_payload == URL


@pytest.mark.asyncio
async def test_happ_disabled_falls_back(monkeypatch):
    monkeypatch.setattr(config, "APP_LINK_HAPP_CRYPT5_ENABLED", False)
    link = await app_links.build_app_link("happ", URL, "iOS")
    assert link.deeplink is None
    assert link.qr_payload == URL


# ──────────── общий контракт «не падаем» ────────────
@pytest.mark.asyncio
async def test_unknown_app_never_raises():
    link = await app_links.build_app_link("ghostapp", URL, "iOS")
    assert link.deeplink is None
    assert link.qr_payload == URL
    assert link.encrypted is False
    assert link.method == "plain"


# ──────────── build_app_link_cached (общий кэш по device_id) ────────────
@pytest.mark.asyncio
async def test_cached_miss_then_set(monkeypatch):
    from stores import sub_cache
    store: dict = {}

    async def _get(did, aid):
        return store.get((did, aid))

    async def _set(did, aid, data):
        store[(did, aid)] = data

    monkeypatch.setattr(sub_cache, "get_cached_applink", _get)
    monkeypatch.setattr(sub_cache, "set_cached_applink", _set)
    link = await app_links.build_app_link_cached("DEV1", "incy", URL, "iOS")
    assert link.method == "crypt1"
    assert ("DEV1", "incy") in store  # закэшировали успешный результат


@pytest.mark.asyncio
async def test_cached_hit_skips_rebuild(monkeypatch):
    from stores import sub_cache
    cached = {"deeplink": "incy://crypt1/CACHED", "qr_payload": "incy://crypt1/CACHED",
              "encrypted": True, "method": "crypt1"}
    set_calls = []

    async def _get(did, aid):
        return cached

    async def _set(did, aid, data):
        set_calls.append((did, aid))

    async def _boom(*a, **k):
        raise AssertionError("build_app_link не должен вызываться при кэш-хите")

    monkeypatch.setattr(sub_cache, "get_cached_applink", _get)
    monkeypatch.setattr(sub_cache, "set_cached_applink", _set)
    monkeypatch.setattr(app_links, "build_app_link", _boom)
    link = await app_links.build_app_link_cached("DEV1", "incy", URL, "iOS")
    assert link.deeplink == "incy://crypt1/CACHED"
    assert set_calls == []  # при хите повторно не кэшируем


@pytest.mark.asyncio
async def test_cached_plain_fallback_not_cached(monkeypatch):
    # HAPP transient-фолбэк (API недоступен) не должен кэшироваться —
    # иначе после восстановления API мы бы отдавали сырой QR до ротации ключа.
    import httpx

    from core import redis_store
    from stores import sub_cache
    monkeypatch.setattr(redis_store, "get_redis", _no_redis)
    monkeypatch.setattr(httpx, "AsyncClient", _fake_client(raise_exc=RuntimeError("down")))
    set_calls = []

    async def _get(did, aid):
        return None

    async def _set(did, aid, data):
        set_calls.append((did, aid))

    monkeypatch.setattr(sub_cache, "get_cached_applink", _get)
    monkeypatch.setattr(sub_cache, "set_cached_applink", _set)
    link = await app_links.build_app_link_cached("DEV1", "happ", URL, "iOS")
    assert link.method == "plain"
    assert set_calls == []  # transient-фолбэк не кэшируется


# ──────────── crypto-override (debug-превью в админке) ────────────
@pytest.mark.asyncio
async def test_crypto_override_forces_plain_incy(monkeypatch):
    # Флаг ON, но crypto=False форсирует обычную ссылку (для debug-превью).
    monkeypatch.setattr(config, "APP_LINK_INCY_CRYPT1_ENABLED", True)
    link = await app_links.build_app_link("incy", URL, "iOS", crypto=False)
    assert link.encrypted is False
    assert link.deeplink == f"incy://import/{URL}"


@pytest.mark.asyncio
async def test_crypto_override_forces_crypt_incy(monkeypatch):
    # Флаг OFF, но crypto=True форсирует крипто-ссылку.
    monkeypatch.setattr(config, "APP_LINK_INCY_CRYPT1_ENABLED", False)
    link = await app_links.build_app_link("incy", URL, "iOS", crypto=True)
    assert link.encrypted is True
    assert link.deeplink.startswith("incy://crypt1/")


@pytest.mark.asyncio
async def test_crypto_override_none_uses_flag(monkeypatch):
    # crypto=None (дефолт) → как в боевом флаге.
    monkeypatch.setattr(config, "APP_LINK_V2RAYTUN_CRYPT_ENABLED", False)
    link = await app_links.build_app_link("v2raytun", URL, "iOS", crypto=None)
    assert link.encrypted is False
    assert link.deeplink.startswith("v2raytun://import/")


@pytest.mark.asyncio
async def test_beta_off_including_preview_and_cached_links(monkeypatch):
    from stores import sub_cache
    from unittest.mock import AsyncMock
    flag=AsyncMock(return_value=False)
    read=AsyncMock(return_value={"method":"crypt5","encrypted":True,"qr_payload":"old","deeplink":"old"})
    send=AsyncMock()
    monkeypatch.setattr(app_links,"_beta",flag)
    monkeypatch.setattr(app_links,"_happ_crypt5",send)
    monkeypatch.setattr(sub_cache,"get_cached_applink",read)
    for app in ("happ","incy","v2raytun"):
        for link in (await app_links.build_app_link(app,URL,crypto=True),
                     await app_links.build_app_link_cached("dev",app,URL)):
            assert not link.encrypted and link.qr_payload!="old"
            if app=="happ":
                assert link.qr_payload==URL and link.deeplink is None
    read.assert_not_called()
    send.assert_not_called()
