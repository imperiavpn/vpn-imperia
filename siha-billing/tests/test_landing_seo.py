from __future__ import annotations

import api.web as w


def test_landing_seo_head_has_ld_and_meta():
    head = w._landing_seo_head()
    assert "application/ld+json" in head
    assert '"alternateName"' in head
    assert "Сиха ВПН" in head          # алиас бренда для Google
    assert 'name="description"' in head
    assert 'property="og:description"' in head
    assert 'rel="canonical"' in head


def test_doc_page_injects_head_extra():
    head = w._landing_seo_head()
    html = w._doc_page(title="SihaVPN — Сиха ВПН", body="<p>x</p>", head_extra=head)
    assert "<p>x</p>" in html
    assert "application/ld+json" in html
    assert "<title>SihaVPN — Сиха ВПН | SihaVPN</title>" in html


def test_doc_page_default_head_extra_empty():
    # Остальные doc-страницы не передают head_extra — .format не должен падать.
    html = w._doc_page(title="Тарифы", body="<p>y</p>")
    assert "<p>y</p>" in html
    assert "<title>Тарифы | SihaVPN</title>" in html
