"""Тесты реле TG-уведомлений для нод appaz-vpn — чистые функции (CI без БД)."""
from __future__ import annotations

from stores import node_notify as nn


# ──────────── deploy-токен (hex, анти-path-traversal) ────────────

def test_valid_relay_token_ok():
    assert nn.valid_relay_token("70d81a1f81ccf53def6ef4a8")      # боевой пример (24 hex)
    assert nn.valid_relay_token("deadBEEF")                       # ровно 8, смешанный регистр
    assert nn.valid_relay_token("a" * 64)                         # верхняя граница


def test_valid_relay_token_bad():
    assert not nn.valid_relay_token("")                           # пусто
    assert not nn.valid_relay_token("abc")                        # короче 8
    assert not nn.valid_relay_token("a" * 65)                     # длиннее 64
    assert not nn.valid_relay_token("../../etc/passwd")           # path-traversal
    assert not nn.valid_relay_token("abcd1234/..")               # слэш
    assert not nn.valid_relay_token("abcd123.")                   # точка
    assert not nn.valid_relay_token("zzzzzzzz")                   # не hex
    assert not nn.valid_relay_token("abcd 1234")                  # пробел


# ──────────── токен бота Telegram ────────────

def test_valid_bot_token():
    assert nn.valid_bot_token("123456789:AAEhBOweik6ad9r_AbCdEfGhIjKlMnOpQrS")
    assert not nn.valid_bot_token("")
    assert not nn.valid_bot_token("nodigits:AAEhBOweik6ad9r_AbCdEfGhIjKlMnOpQ")
    assert not nn.valid_bot_token("123456789:short")              # секрет < 20
    assert not nn.valid_bot_token("123456789AAEhBOweik6ad9r")     # нет двоеточия
    assert not nn.valid_bot_token("123:AA Eh\ninject:1")          # пробел/перенос → мусор


# ──────────── chat_id ────────────

def test_valid_chat_id():
    assert nn.valid_chat_id("123456789")                          # личка
    assert nn.valid_chat_id("-1001234567890")                     # супергруппа
    assert not nn.valid_chat_id("")
    assert not nn.valid_chat_id("12.3")
    assert not nn.valid_chat_id("abc")
    assert not nn.valid_chat_id("1 2 3")
    assert not nn.valid_chat_id("-")                              # один минус


# ──────────── sanitize_text ────────────

def test_sanitize_text_keeps_newlines_tabs():
    assert nn.sanitize_text("Логин: admin\nПароль: 12345\tок") == \
        "Логин: admin\nПароль: 12345\tок"


def test_sanitize_text_strips_control_and_trims():
    # \x00, \x07 (bell), \x1b (ESC), \x7f (DEL) выбрасываются; края тримятся.
    assert nn.sanitize_text("  a\x00b\x07c\x1bd\x7fe  ") == "abcde"


def test_sanitize_text_empty():
    assert nn.sanitize_text("") == ""
    assert nn.sanitize_text(None) == ""        # type: ignore[arg-type]
    assert nn.sanitize_text("   \n\t  ") == ""  # только пробелы/переносы → пусто после strip


def test_sanitize_text_caps_length():
    out = nn.sanitize_text("x" * 5000)
    assert len(out) == nn.MAX_TEXT_LEN == 4000


# ──────────── parse_mode whitelist ────────────

def test_normalize_parse_mode():
    assert nn.normalize_parse_mode("MarkdownV2") == "MarkdownV2"
    assert nn.normalize_parse_mode("HTML") == "HTML"
    assert nn.normalize_parse_mode("Markdown") == "Markdown"
    assert nn.normalize_parse_mode("") == ""
    assert nn.normalize_parse_mode("  HTML  ") == "HTML"
    assert nn.normalize_parse_mode("evil") == ""      # неизвестное → plain
    assert nn.normalize_parse_mode(None) == ""        # type: ignore[arg-type]


# ──────────── validate_relay_request (агрегат) ────────────

_GOOD_BOT = "123456789:AAEhBOweik6ad9r_AbCdEfGhIjKlMnOpQrS"


def test_validate_ok():
    ok, reason, clean = nn.validate_relay_request(
        "70d81a1f81ccf53def6ef4a8", _GOOD_BOT, "-100123", "Привет\nмир")
    assert ok and reason == "ok"
    assert clean == {"chat_id": "-100123", "text": "Привет\nмир", "parse_mode": ""}


def test_validate_ok_with_parse_mode():
    ok, _, clean = nn.validate_relay_request(
        "abcd1234", _GOOD_BOT, "123", "*bold*", "MarkdownV2")
    assert ok
    assert clean["parse_mode"] == "MarkdownV2"


def test_validate_ok_strips_whitespace_around_fields():
    ok, reason, clean = nn.validate_relay_request(
        "  abcd1234  ", f"  {_GOOD_BOT}  ", "  123  ", "hi")
    assert ok and reason == "ok"
    assert clean["chat_id"] == "123"


def test_validate_bad_token():
    ok, reason, clean = nn.validate_relay_request("../x", _GOOD_BOT, "123", "hi")
    assert not ok and reason == "bad_token" and clean == {}


def test_validate_bad_bot_token():
    ok, reason, _ = nn.validate_relay_request("abcd1234", "nope", "123", "hi")
    assert not ok and reason == "bad_bot_token"


def test_validate_bad_chat_id():
    ok, reason, _ = nn.validate_relay_request("abcd1234", _GOOD_BOT, "xx", "hi")
    assert not ok and reason == "bad_chat_id"


def test_validate_empty_text():
    # текст из одних управляющих символов → после sanitize пусто → empty_text
    ok, reason, _ = nn.validate_relay_request("abcd1234", _GOOD_BOT, "123", "\x00\x07")
    assert not ok and reason == "empty_text"


def test_validate_order_token_first():
    # невалидно всё сразу → первым ловится токен (гейт порядка проверок)
    ok, reason, _ = nn.validate_relay_request("bad", "bad", "bad", "")
    assert not ok and reason == "bad_token"
