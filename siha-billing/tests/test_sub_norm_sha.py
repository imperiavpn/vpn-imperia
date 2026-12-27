"""Нормализация тела /sub перед сверкой «до/после» деплоя.

Функция зануляет ТОЛЬКО самоменяющиеся поля (REALITY shortId / sid). Главное
свойство, которое проверяют тесты: она не должна маскировать НИЧЕГО другого —
иначе регресс-чек перестанет ловить регрессии и будет давать ложное «всё ок».
"""
import base64
import importlib.util
import pathlib

import pytest

_MOD_PATH = (pathlib.Path(__file__).resolve().parent.parent
             / "scripts" / "audit" / "sub_norm_sha.py")
_spec = importlib.util.spec_from_file_location("sub_norm_sha", _MOD_PATH)
sub_norm_sha = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sub_norm_sha)
norm = sub_norm_sha.normalized_sha


def _json_cfg(short_id: str, server: str = "1.2.3.4") -> bytes:
    return (
        '{"outbounds":[{"tag":"a","settings":{"vnext":[{"address":"' + server + '",'
        '"users":[{"id":"11111111-1111-1111-1111-111111111111"}]}]},'
        '"streamSettings":{"realitySettings":{"shortId":"' + short_id + '",'
        '"serverName":"cdn.ozon.ru"}}}]}'
    ).encode("utf-8")


def _plain_sub(sid: str, server: str = "1.2.3.4") -> bytes:
    links = (f"vless://u@{server}:443?sid={sid}&sni=x#NL\n"
             f"vless://u@5.6.7.8:443?sid=bb#DE")
    return base64.b64encode(links.encode("utf-8"))


# ── что нормализация ОБЯЗАНА гасить ───────────────────────────────────────────

@pytest.mark.parametrize("a,b", [("SID_A", "qq"), ("aaaa", "1796db6eb82f70"), ("", "cf8e")])
def test_json_short_id_ignored(a, b):
    """shortId разной длины — тело считается эквивалентным."""
    assert norm(_json_cfg(a)) == norm(_json_cfg(b))


@pytest.mark.parametrize("a,b", [("aaaa", "cccccccc"), ("6d097cdf", "29dedbf1be")])
def test_plain_sid_ignored(a, b):
    """sid внутри vless-ссылки (тело приходит base64) — тоже эквивалентно."""
    assert norm(_plain_sub(a)) == norm(_plain_sub(b))


# ── что нормализация НЕ ДОЛЖНА гасить (иначе чек бесполезен) ─────────────────

def test_server_change_detected():
    assert norm(_plain_sub("aaaa", "1.2.3.4")) != norm(_plain_sub("aaaa", "9.9.9.9"))


def test_json_server_change_detected():
    assert norm(_json_cfg("x", "1.2.3.4")) != norm(_json_cfg("x", "9.9.9.9"))


def test_uuid_change_detected():
    """Смена UUID клиента = смена ключа. Замаскировать это нельзя."""
    base = _json_cfg("x")
    other = base.replace(b"11111111-1111-1111-1111-111111111111",
                         b"22222222-2222-2222-2222-222222222222")
    assert norm(base) != norm(other)


def test_sni_change_detected():
    a = _json_cfg("x")
    assert norm(a) != norm(a.replace(b"cdn.ozon.ru", b"www.nexusmods.com"))


def test_missing_link_detected():
    """Пропала одна ссылка из подписки — обязано отличаться."""
    full = _plain_sub("aaaa")
    short = base64.b64encode(b"vless://u@1.2.3.4:443?sid=aaaa&sni=x#NL")
    assert norm(full) != norm(short)


def test_sid_not_confused_with_other_params():
    """`sid=` зануляется, а похожие имена параметров — нет."""
    a = base64.b64encode(b"vless://u@1.2.3.4:443?sid=aa&psid=X&spx=%2F#NL")
    b = base64.b64encode(b"vless://u@1.2.3.4:443?sid=bb&psid=Y&spx=%2F#NL")
    assert norm(a) != norm(b)          # psid различается → должно отличаться


# ── устойчивость: функция вызывается на любом теле, включая мусор ────────────

def test_html_error_page_stable():
    """Тело 502 от nginx — не base64 и не json; должно хешироваться без падения."""
    page = b"<html><head><title>502 Bad Gateway</title></head></html>"
    assert norm(page) == norm(page)
    assert len(norm(page)) == 16


def test_empty_body():
    assert len(norm(b"")) == 16


def test_broken_base64_does_not_raise():
    assert len(norm(b"!!! not base64 !!!")) == 16
