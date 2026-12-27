"""Тесты вырезания разметки inline-кнопок бота на публичных doc-страницах.

Регрессия (сен-2026): bot_messages для terms_of_service/privacy_policy хранят
[[Текст|cmd:NAME]] для кнопок бота. На сайте кнопок нет — маркер должен быть
вырезан, а не протекать сырым текстом в /terms и /privacy.
Чистая логика — без БД/FastAPI-рантайма.
"""
from __future__ import annotations

from api.web import _doc_html, _strip_bot_buttons


def test_strip_cmd_button():
    assert _strip_bot_buttons("Текст\n[[🏠 Главное меню|cmd:main_menu]]") == "Текст"


def test_strip_url_button():
    assert _strip_bot_buttons("A\n[[Открыть|url:https://t.me/x]]\nB") == "A\n\nB"


def test_strip_multiple_buttons():
    src = "Соглашение\n[[Назад|cmd:back]]\n[[Меню|cmd:main_menu]]"
    assert _strip_bot_buttons(src) == "Соглашение"


def test_no_buttons_unchanged():
    assert _strip_bot_buttons("Просто текст без кнопок") == "Просто текст без кнопок"


def test_none_and_empty():
    assert _strip_bot_buttons(None) == ""
    assert _strip_bot_buttons("") == ""


def test_collapses_blank_gaps_left_by_buttons():
    # 3+ переводов строки после выреза схлопываются в двойной (как в боте).
    assert _strip_bot_buttons("A\n\n[[x|cmd:y]]\n\nB") == "A\n\nB"


def test_doc_html_strips_buttons_and_newlines():
    # _doc_html вырезает кнопки И переводит \n в <br>.
    out = _doc_html("Политика\n[[Меню|cmd:main_menu]]")
    assert "[[" not in out
    assert "cmd:" not in out
    assert out == "Политика"


def test_doc_html_keeps_body_html_tags():
    # <b>/<i> из bot_messages не трогаем.
    out = _doc_html("<b>Важно</b>\nвторая строка")
    assert out == "<b>Важно</b><br>вторая строка"
