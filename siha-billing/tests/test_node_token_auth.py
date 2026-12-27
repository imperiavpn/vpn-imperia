"""Чистые функции пароля/тикета токена заведения ноды. Тест=бой; БД/сеть не нужны."""
from __future__ import annotations

from stores import node_token_auth as nta

_SECRET = "test-admin-secret"
_TOK = "244e7948321370f2f9fa317e"


# ── тикет ──
def test_make_verify_ticket_roundtrip():
    t = nta.make_ticket(_SECRET, _TOK, now=1000)
    assert nta.verify_ticket(_SECRET, _TOK, t, now=1000)        # сразу валиден
    assert nta.verify_ticket(_SECRET, _TOK, t, now=1000 + nta.TICKET_TTL_SEC - 1)
    assert not nta.verify_ticket(_SECRET, _TOK, t, now=1000 + nta.TICKET_TTL_SEC)  # истёк (exp<=now)


def test_ticket_token_normalized():
    t = nta.make_ticket(_SECRET, _TOK.upper(), now=0)           # ВХОД в upper
    assert nta.verify_ticket(_SECRET, _TOK, t, now=0)           # сверка в lower — ок


def test_ticket_wrong_token_or_secret_or_tamper():
    t = nta.make_ticket(_SECRET, _TOK, now=0)
    assert not nta.verify_ticket(_SECRET, "2a1b3ea928067c54fabbb4f3", t, now=0)  # чужой токен
    assert not nta.verify_ticket("other-secret", _TOK, t, now=0)                 # чужой секрет
    tok, exp, sig = t.split(".")
    assert not nta.verify_ticket(_SECRET, _TOK, f"{tok}.{exp}.{sig[:-1]}0", now=0)  # подмена подписи
    # продление срока в теле без пересчёта подписи не проходит
    assert not nta.verify_ticket(_SECRET, _TOK, f"{tok}.{int(exp)+99999}.{sig}", now=0)


def test_ticket_malformed():
    for bad in ("", "a.b", "a.b.c.d", "x.y.z", f"{_TOK}.notint.deadbeef"):
        assert not nta.verify_ticket(_SECRET, _TOK, bad, now=0)


def test_make_ticket_rejects_bad_token():
    import pytest
    with pytest.raises(ValueError):
        nta.make_ticket(_SECRET, "../evil", now=0)


# ── gen ──
def test_gen_token_is_valid_hex():
    from stores import node_tokens as nt
    tok = nta.gen_token()
    assert nt.valid_token(tok) and len(tok) == 32
    assert nta.gen_token() != nta.gen_token()       # не постоянный


def test_gen_confirm_id_unique():
    assert nta.gen_confirm_id() != nta.gen_confirm_id()
    assert len(nta.gen_confirm_id()) >= 32


# ── пароль (bcrypt) ──
def test_password_hash_check():
    h = nta.hash_password("hunter2")
    assert h.startswith("$2") and nta.check_password("hunter2", h)
    assert not nta.check_password("wrong", h)
    assert not nta.check_password("hunter2", None)   # нет хеша
    assert not nta.check_password("hunter2", "")     # пустой хеш


# ── confirm_usable ──
def test_confirm_usable():
    base = {"kind": "set", "used_at": None, "expires_epoch": 2000.0}
    assert nta.confirm_usable(base, now_epoch=1999) == (True, "")
    assert nta.confirm_usable(None, now_epoch=0)[1] == "not_found"
    assert nta.confirm_usable({**base, "used_at": "x"}, now_epoch=1999)[1] == "used"
    assert nta.confirm_usable({**base, "expires_epoch": 1000.0}, now_epoch=1999)[1] == "expired"
    assert nta.confirm_usable({**base, "kind": "junk"}, now_epoch=1999)[1] == "bad_kind"


def test_valid_kind():
    assert nta.valid_kind("set") and nta.valid_kind("reset") and nta.valid_kind("remove")
    assert not nta.valid_kind("") and not nta.valid_kind("delete")
