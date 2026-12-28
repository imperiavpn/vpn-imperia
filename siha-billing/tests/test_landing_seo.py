"""Only profile-controlled origins appear in metadata."""
import json
import re

import pytest

from api import public
from core import imperia
from stores import landing_store


@pytest.mark.parametrize("view", public.PAGES)
def test_public_metadata(view):
    html = public.render(view, [], {}, landing_store.load())
    schema = re.search(r'<script type="application/ld\+json">([^<]+)</script>', html)
    data = json.loads(schema[1])
    assert data["name"] == "VPN Imperia" and data["alternateName"] == "Imperia VPN"
    assert data["url"] == imperia.SITE + "/"
    assert 'name="description"' in html and 'property="og:description"' in html
    assert f'rel="canonical" href="{imperia.SITE}/{view}"' in html
    assert f"<title>{public.PAGES[view]} | VPN Imperia</title>" in html
    assert 'content="noindex,nofollow"' in html
    assert html.count("<h1") == 1
