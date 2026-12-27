"""Тесты чистой логики кнопок карточки подписки (stores.sub_buttons).
Тест=бой: /sub (web._build_sub_response) зовёт ровно эти функции.

Правило: НАБОР = [site, bot, support][:slots]; ЕДИНСТВЕННОЕ исключение —
slots==1 И только TG → [bot]."""
from __future__ import annotations

from stores import sub_buttons as sb

_SITE = "https://siha.one/?login=1"
_BOT = "https://t.me/sihavpn_bot"
_SUP = "https://t.me/siha_support_bot"


def test_roles_one_slot():
    # v2raytun (1 слот): только TG → бот; иначе → сайт
    assert sb.choose_sub_roles(True, False, 1) == ["bot"]       # только TG
    assert sb.choose_sub_roles(False, True, 1) == ["site"]      # только почта
    assert sb.choose_sub_roles(True, True, 1) == ["site"]       # почта+TG


def test_roles_two_slots_always_site_bot():
    # HAPP (2 слота): ВСЕГДА [site, bot], любой набор способов входа
    assert sb.choose_sub_roles(True, False, 2) == ["site", "bot"]
    assert sb.choose_sub_roles(False, True, 2) == ["site", "bot"]
    assert sb.choose_sub_roles(True, True, 2) == ["site", "bot"]


def test_roles_three_slots_always_site_bot_support():
    # INCY (3 слота): ВСЕГДА [site, bot, support]
    assert sb.choose_sub_roles(True, False, 3) == ["site", "bot", "support"]
    assert sb.choose_sub_roles(False, True, 3) == ["site", "bot", "support"]
    assert sb.choose_sub_roles(True, True, 3) == ["site", "bot", "support"]


def test_roles_slots_clamped_and_default():
    assert sb.choose_sub_roles(True, True, 9) == ["site", "bot", "support"]   # >3 → 3
    assert sb.choose_sub_roles(True, True, 0) == ["site"]                      # <1 → 1
    assert sb.choose_sub_roles(True, True, None) == ["site"]                   # мусор → 1
    assert sb.choose_sub_roles(False, False, 2) == ["site", "bot"]             # нет входов → набор


def test_headers_fork_three_slots():
    """INCY (3 слота): site→web_page, bot→announce, support→support."""
    h = sb.sub_button_urls("incy", True, True, 3,
                           site_url=_SITE, bot_url=_BOT, support_url=_SUP)
    assert h == {"web_page": _SITE, "announce": _BOT, "support": _SUP}


def test_headers_fork_three_slots_email_only_still_all():
    """INCY: даже только почта → все три (site+bot+support)."""
    h = sb.sub_button_urls("incy", False, True, 3,
                           site_url=_SITE, bot_url=_BOT, support_url=_SUP)
    assert h == {"web_page": _SITE, "announce": _BOT, "support": _SUP}


def test_headers_fork_two_slots_site_and_bot():
    """HAPP (2 слота): site→web_page, bot→announce, support пусто."""
    h = sb.sub_button_urls("happ", True, True, 2,
                           site_url=_SITE, bot_url=_BOT, support_url=_SUP)
    assert h["web_page"] == _SITE
    assert h["announce"] == _BOT
    assert h["support"] == ""


def test_headers_generic_single_slot_reads_only_announce():
    """v2raytun (generic, 1 слот): единственная ссылка идёт в announce-url."""
    h = sb.sub_button_urls("generic", True, True, 1,
                           site_url=_SITE, bot_url=_BOT, support_url=_SUP)
    assert h["announce"] == _SITE     # slots=1, есть почта → site, у generic в announce
    assert h["web_page"] == "" and h["support"] == ""


def test_headers_generic_tg_only_bot_in_announce():
    h = sb.sub_button_urls("generic", True, False, 1,
                           site_url=_SITE, bot_url=_BOT, support_url=_SUP)
    assert h["announce"] == _BOT      # tg-only + 1 слот → bot, у generic в announce
