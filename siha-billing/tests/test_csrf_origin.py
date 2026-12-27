"""Тесты CSRF-origin админки: www/apex-сиблинги разрешены (боевой баг окт-2026,
админка открыта на www.<MAIN_DOMAIN> под VPN-direct → свой же Origin-щит резал POST)."""
from core import security_utils as su


def test_with_www_siblings():
    assert su.with_www_siblings(["sihavpn.site"]) == {"sihavpn.site", "www.sihavpn.site"}
    assert su.with_www_siblings(["www.sihavpn.site"]) == {"www.sihavpn.site", "sihavpn.site"}
    assert su.with_www_siblings(["  Sihavpn.Site  "]) == {"sihavpn.site", "www.sihavpn.site"}  # trim+lower
    assert su.with_www_siblings(["", "   "]) == set()
    assert su.with_www_siblings([]) == set()
    # несколько доменов — каждому свой сиблинг
    assert su.with_www_siblings(["a.com", "b.net"]) == {
        "a.com", "www.a.com", "b.net", "www.b.net"}


def test_csrf_accepts_www_origin():
    """Боевой сценарий: MAIN_DOMAIN=sihavpn.site, админка открыта на www → POST проходит."""
    allowed = su.with_www_siblings(["sihavpn.site"])
    assert su.origin_matches("https://www.sihavpn.site", allowed) is True   # ← раньше резалось
    assert su.origin_matches("https://sihavpn.site", allowed) is True
    assert su.origin_matches("https://evil.com", allowed) is False          # чужой — режем
