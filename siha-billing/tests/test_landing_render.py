"""Public HTTP, catalogue, escaping and local-only navigation."""
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import check_package
from api import public, web
from core import imperia
from core.subscriptions import Tier
from stores import landing_store


@pytest.fixture
def catalogue():
    return [
        dict(id=19, name="Полгода", duration_days=180, description="Фиксированный",
             tiers=[Tier(1, 150005)]),
        dict(id=2**56 + 1, name="Год", duration_days=365, description="Любая сеть",
             tiers=[Tier(2, 275000), Tier(3, 340050), Tier(5, 510000)]),
    ]


@pytest.fixture
def pool(monkeypatch, catalogue):
    db = MagicMock()
    monkeypatch.setattr(web.app.state, "db", db, raising=False)
    monkeypatch.setattr(public.subscriptions, "catalogue", AsyncMock(return_value=catalogue))
    return db


def browser():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app), base_url=imperia.SITE)


@pytest.mark.asyncio
@pytest.mark.parametrize("view", public.PAGES)
async def test_public_page_is_read_only_without_auth(pool, view):
    async with browser() as client:
        response = await client.get("/" + view)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert "default-src 'self'" in response.headers["content-security-policy"]
        assert not response.cookies
        assert 'src="/assets/public.js"' in response.text
        assert 'href="/assets/imperial.css"' in response.text
        assert 'data-example="true"' not in response.text
        assert (await client.post("/" + view)).status_code == 403
        if view not in ("", "pricing"):
            pool.acquire.assert_not_called()
        if view in public.LEGAL:
            assert "Проект документа" in response.text
            assert all(f'href="/{key}"' in response.text for key in public.LEGAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("file", public.ASSETS)
async def test_local_styles_script_and_artwork(file):
    async with browser() as client:
        path = "/assets/" + file
        response = await client.get(path)
        assert response.status_code == 200 and response.content
        assert response.headers["content-type"].startswith(public.ASSETS[file])
        assert (await client.head(path)).content == b""
        assert (await client.post(path)).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/assets/shell.html", "/assets/secret", "/assets/%2e%2e/core/config.py",
                                  "/assets/admin_dashboard.js", "/assets/sub/crown.svg"])
async def test_asset_allowlist(path):
    async with browser() as client:
        assert (await client.get(path)).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/pricing"])
async def test_catalogue_tiers_and_selected_price(pool, path):
    async with browser() as client:
        response = await client.get(path, params={"tariff": str(2**56 + 1), "devices": "3", "price": "1"})
        html = response.text
        assert "Год · 3 устройства" in html and "За 365 дней" in html
        assert "3 400,50 ₽" in html and "1 500,05 ₽" in html
        assert "Любая сеть" in html and "Количество устройств фиксировано" in html
        assert "demo-90" not in html and "Стоимость показана для примера" not in html
        assert (await client.get(path + "?tariff=19&devices=5")).text.count("Полгода · 1 устройство") >= 1


@pytest.mark.asyncio
async def test_database_failure_does_not_substitute_demo_prices(pool):
    public.subscriptions.catalogue.side_effect = TimeoutError
    async with browser() as client:
        response = await client.get("/pricing")
        assert response.status_code == 503 and "900 ₽" not in response.text
        assert (await client.get("/instructions")).status_code == 200


def test_defaults_and_demo_are_never_real_tariffs():
    cfg = landing_store.load()
    html = public.render("", [], {}, cfg)
    assert 'data-example="true"' in html
    assert "Стоимость показана для примера" in html
    assert "3 месяца · 2 устройства" in html and "90 дней доступа за 900 ₽" in html
    assert all(f'id="{key}"' in html for key in public.SECTIONS)
    assert all(name in html for name in ("Happ", "INCY", "v2rayTun"))
    without_credit = html.replace('href="https://t.me/MuhammadAmadi"', "", 1)
    assert not any(token in without_credit for token in ("vless://", "t.me/", "api.happ", "onclick="))


def test_html_and_attribute_escaping(catalogue):
    unsafe = '"><script>alert(1)</script>'
    catalogue[0].update(name=unsafe, description=unsafe)
    cfg = landing_store.load()
    cfg["hero"]["title_line1"] = unsafe
    cfg["faq"]["items"][0]["question"] = unsafe
    html = public.render("", catalogue, {"tariff": unsafe}, cfg)
    assert unsafe not in html and html.count("&lt;script&gt;") >= 4
    assert "&quot;&gt;" in html


@pytest.mark.parametrize(("count", "expected"), [
    (1, "день"), (11, "дней"), (21, "день"), (32, "дня"), (114, "дней"), (365, "дней"),
])
def test_russian_labels(count, expected):
    assert public.quantity(count, ("день", "дня", "дней")) == f"{count} {expected}"


def test_prices_never_pass_through_float():
    assert public.money(0) == "0 ₽"
    assert public.money(2**63 - 1) == "92 233 720 368 547 758,07 ₽"

@pytest.mark.parametrize("query", [
    {"tariff": "demo-90"}, {"tariff": "19", "devices": "7"}, {"tariff": "deleted"},
])
def test_unavailable_choice_is_explicit(catalogue, query):
    html = public.render("pricing", catalogue, query, {})
    assert "Вариант по ссылке недоступен" in html
    assert "Полгода · 1 устройство" in html
    assert "demo-90" not in html


def test_partial_local_override_preserves_defaults(tmp_path, monkeypatch):
    cfg = tmp_path / "landing.json"
    cfg.write_text('{"hero":{"title_line1":"Проверка"}}', encoding="utf-8")
    monkeypatch.setattr(landing_store.config_files, "_safe_path", lambda name: cfg)
    data = landing_store.load()
    assert data["hero"]["title_line1"] == "Проверка"
    assert data["hero"]["title_line2"] and data["faq"]["items"]


@pytest.mark.asyncio
async def test_humans_is_public_text_only(pool):
    async with browser() as client:
        response = await client.get("/humans.txt")
        assert response.status_code == 200 and not response.cookies
        assert response.headers["content-type"].startswith("text/plain")
        assert all(key in response.text for key in ("Muhammad Amadi", "@MuhammadAmadi", "type.92@mail.ru"))
        head = await client.head("/humans.txt")
        assert head.status_code == 200 and not head.content
        assert head.headers["content-length"] == str(len(response.content))
        assert (await client.post("/humans.txt")).status_code == 403
        assert (await client.get("/assets/humans.txt")).status_code == 403
        pool.acquire.assert_not_called()


def test_package_only_exempts_one_exact_credit_link():
    path = "frontend/public/shell.html"
    shell = public.TEMPLATES["shell"].template
    check_package.check_text(path, shell)
    url = "https://t.me/MuhammadAmadi"
    for invalid in [shell + shell, shell.replace(url, url + "?start=another"),
                    shell + f'<img src="{url}">', shell.replace("noopener noreferrer", "opener")]:
        with pytest.raises(ValueError, match="remote HTML destination"):
            check_package.check_text(path, invalid)
