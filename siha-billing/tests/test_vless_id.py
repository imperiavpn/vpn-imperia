"""Тесты короткого vless-id / device_id (анти-ТСПУ, HEX12). Чистые — без БД/сети.

device_id в проекте = vless `id` на всех нодах = компонент URL подписки. `short=True`
делает его HEX12 (12 hex), чтобы ТСПУ не блокировал по длинным UUID в пути. xray
принимает любую строку <30 байт как vless id (маппит в UUIDv5) — Xray-docs.
"""
from core import utils


def test_gen_vless_id_short_is_hex12():
    for _ in range(50):
        s = utils.gen_vless_id(short=True)
        assert len(s) == 12
        assert all(c in "0123456789abcdef" for c in s)
        assert utils.is_short_vless_id(s)


def test_gen_vless_id_long_is_uuid4():
    s = utils.gen_vless_id(short=False)
    assert len(s) == 36 and s.count("-") == 4
    assert not utils.is_short_vless_id(s)


def test_gen_vless_id_default_is_long():
    # дефолт (флаг off) — прежнее поведение uuid4
    assert len(utils.gen_vless_id()) == 36


def test_gen_vless_id_short_unique():
    # 48 бит → практически без коллизий на небольшой выборке
    seen = {utils.gen_vless_id(short=True) for _ in range(2000)}
    assert len(seen) == 2000


def test_is_short_vless_id_rejects():
    assert not utils.is_short_vless_id("A1B2C3D4E5F6")        # верхний регистр
    assert not utils.is_short_vless_id("a1b2c3d4e5f")         # 11 символов
    assert not utils.is_short_vless_id("a1b2c3d4e5f6a")       # 13 символов
    assert not utils.is_short_vless_id("a1b2c3d4e5fg")        # 'g' не hex
    assert not utils.is_short_vless_id("550e8400-e29b-41d4-a716-446655440000")  # uuid4
    assert not utils.is_short_vless_id(None)
    assert not utils.is_short_vless_id(123456789012)
