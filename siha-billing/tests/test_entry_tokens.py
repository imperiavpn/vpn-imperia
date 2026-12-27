"""Unit-тесты stores.entry_tokens — чистые функции (без Redis).

Проверяют allowlist намерений `then`, безопасный редирект после логина и
сборку ссылки входа. mint_or_reuse (с Redis) тут НЕ тестируем — это боевой
путь с I/O; покрыты именно чистые куски, которые решают логику.
"""
from __future__ import annotations

from stores import entry_tokens as et


def test_normalize_then_allowlist():
    assert et.normalize_then("linkgoogle") == "linkgoogle"
    # не из allowlist / мусор / пусто → '' (обычный вход)
    assert et.normalize_then("topup") == ""
    assert et.normalize_then("") == ""
    assert et.normalize_then(None) == ""
    assert et.normalize_then("  linkgoogle  ") == "linkgoogle"   # трим
    # попытка инъекции query/редиректа — отбрасывается
    assert et.normalize_then("linkgoogle&x=1") == ""
    assert et.normalize_then("//evil.example") == ""


def test_cabinet_dest_only_fixed_strings():
    assert et.cabinet_dest("linkgoogle") == "/cabinet?linkgoogle=1"
    assert et.cabinet_dest("") == "/cabinet"
    assert et.cabinet_dest(None) == "/cabinet"
    # неизвестное намерение → обычный кабинет (не пробрасываем)
    assert et.cabinet_dest("evil") == "/cabinet"
    # что бы ни пришло — только два фиксированных значения
    assert et.cabinet_dest("linkgoogle%0d%0a") == "/cabinet"


def test_build_entry_url():
    base = "https://lk.example.com"
    tok = "ABC123"
    assert et.build_entry_url(base, tok) == "https://lk.example.com/auth/from_bot/ABC123"
    assert et.build_entry_url(base, tok, "linkgoogle") == \
        "https://lk.example.com/auth/from_bot/ABC123?then=linkgoogle"
    # неизвестное намерение не добавляется в query
    assert et.build_entry_url(base, tok, "evil") == \
        "https://lk.example.com/auth/from_bot/ABC123"
    # базовый URL со слэшем на конце не плодит двойной слэш
    assert et.build_entry_url("https://lk.example.com/", tok) == \
        "https://lk.example.com/auth/from_bot/ABC123"


def test_redis_key_helpers():
    assert et.tg_key("tok") == "entry:tg:tok"
    assert et.user_key(42) == "entry:user:42"
