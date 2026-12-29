"""Бренд сайта (core/brand.py): знак «щит SV» (фавикон/иконки) и анимированный лого
«SIHA VPN SECURE» (варианты «diverge» — шапки, растянуты ×1.5 по ширине; «retract» —
телефон-макет на главной в раскладке «wide»: SIHA VPN / SECURE).

Тест=бой: разметка/CSS, белый список ассетов, кэш-заголовки — те же функции, что
зовёт api/web.py (шапки лендинга/doc/ЛК, роуты /api/brand/*, /favicon.ico, /logo.png).
"""
from __future__ import annotations

import asyncio
import math
import re

import api.web as w
from core import brand
from stores import edge_proxy


def test_all_assets_present_in_repo():
    # Файлы ассетов коммитятся вместе с кодом — иначе на проде лого/фавикон = 404.
    for name in brand.ASSETS:
        assert brand.asset_path(name) is not None, name
        assert re.fullmatch(r"[0-9a-f]{10}", brand.asset_version(name)), name


def test_asset_whitelist_blocks_unknown_and_traversal():
    for bad in ("../config.py", "..%2Fconfig.py", "logo.png", "brand/favicon.ico", ""):
        assert brand.asset_path(bad) is None
    # Неизвестное имя → URL без версии (fail-soft, страница не падает).
    assert brand.asset_url("nope.png") == "/api/brand/nope.png"


def test_brand_urls_reachable_via_edge_lk_domains():
    # serve_lk edge-домены проксируют только /auth/, /cabinet, /api/ — ассеты
    # обязаны жить под одним из них, иначе на edge лого/фавикон пропадут.
    assert any(brand.URL_PREFIX.startswith(p) for p in edge_proxy._LK_LOCATIONS)
    assert brand.asset_url("favicon-32.png").startswith("/api/brand/favicon-32.png?v=")


def test_cache_headers_immutable_only_for_current_version():
    v = brand.asset_version("logo-main.webp")
    assert "immutable" in brand.cache_headers("logo-main.webp", v)["Cache-Control"]
    for stale in (None, "", "deadbeef00"):
        cc = brand.cache_headers("logo-main.webp", stale)["Cache-Control"]
        assert "immutable" not in cc and "max-age=86400" in cc


def test_favicon_links():
    links = brand.favicon_links()
    assert 'rel="icon" type="image/png" sizes="32x32" href="/api/brand/favicon-32.png?v=' in links
    assert 'rel="apple-touch-icon"' in links and "/api/brand/apple-touch-icon.png?v=" in links


def test_logo_html_layers_and_size():
    h = brand.logo_html(44, height_sm=52)
    # Слои в порядке наложения: основа, цепь справа-сверху, слева-снизу, продолжение
    # цепи d (обрезано у конца d — выезжает из-под SECURE при расхождении), SECURE.
    assert re.findall(r'class="sb-(\w+)"', h) == ["main", "tr", "bl", "blx", "bl", "sec"]
    assert '<span class="sb-blx"><img class="sb-bl" src="/api/brand/logo-bl-ext.webp?v=' in h
    assert "--sb-h:44px;--sb-hs:52px" in h
    assert f'role="img" aria-label="{w.project.brand()}"' in h
    assert 'class="siha-brand"' in h          # анимированный по умолчанию
    assert 'width="62" height="44"' in h      # 44 × (243/173) ≈ 62


def test_logo_html_static_and_escaping():
    h = brand.logo_html(40, animated=False, label='a"b<c')
    assert 'class="siha-brand siha-brand--static"' in h
    assert "--sb-hs" not in h
    assert 'aria-label="a&quot;b&lt;c"' in h


def test_logo_css_animation_cycle():
    css = brand.logo_css()
    # 30-с цикл (владелец: минута — слишком долго), первый прогон через 1 с.
    assert brand.PERIOD_SEC == 30.0
    for kf in ("siha-brandTr", "siha-brandBl", "siha-brandSec"):
        assert f"@keyframes {kf}" in css
        assert f"animation:{kf} 30s infinite var(--sb-dl,1s)" in css
    # Цепи сошлись к 2.7 с (= 9% цикла), SECURE — полный оборот.
    assert "9.000%,100%{transform:translate(0,0)}" in css
    assert "rotateY(360deg)" in css
    # Адаптивный размер с брейкпоинта sm, без JS.
    assert "@media (min-width:640px){.siha-brand{--sb-c:var(--sb-hs" in css
    # Доступность: reduce-motion и статичный вариант анимацию гасят.
    assert ("@media (prefers-reduced-motion:reduce){.siha-brand img,.siha-brand .sb-w"
            "{animation:none!important}}") in css
    assert ".siha-brand--static img,.siha-brand--static .sb-w{animation:none!important}" in css


def _poly(d: str) -> list[tuple[float, float]]:
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", d)]
    return list(zip(nums[0::2], nums[1::2], strict=True))


def test_wire_paths_start_at_pin_and_lengths_match():
    # Осевая начинается В ПИНЕ (втягивание идёт к точке), длина = сумма отрезков
    # (dasharray/dashoffset в CSS считаются от неё), точки — внутри кадра.
    for k, ((px, py), length, d) in brand.WIRES.items():
        pts = _poly(d)
        assert pts[0] == (px, py), k
        real = sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
        assert abs(real - length) < 0.2, (k, real, length)
        assert all(0 <= x <= brand.FRAME_W and 0 <= y <= brand.FRAME_H for x, y in pts), k


def test_wires_css_retract_then_extend():
    css = brand.wires_css()
    for k, (_pin, length, _d) in brand.WIRES.items():
        L = f"{length:g}"
        # dash = вся дорожка, зазор 2×: при dashoffset=L видимой части нет (втянулась).
        assert f".siha-brand .sb-w{k}{{stroke-dasharray:{L} {2 * length:g};" in css
        assert f"animation:siha-brandW{k} 30s infinite var(--sb-dl,1s)" in css
        kf = re.search(r"@keyframes siha-brandW" + k + r"\{(.*?)\}\}", css).group(1)
        assert kf.startswith("0%{stroke-dashoffset:0;")
        assert f"2.667%{{stroke-dashoffset:{L};" in kf          # втянулась к 0.8 с
        assert f"6.333%{{stroke-dashoffset:{L};" in kf          # держит, пока SECURE крутится
        assert kf.endswith("9.000%,100%{stroke-dashoffset:0")    # вытянулась к 2.7 с


def test_logo_retract_markup():
    h1 = brand.logo_html(40, variant="retract")
    h2 = brand.logo_html(40, variant="retract")
    assert re.findall(r'<img class="sb-(\w+)"', h1) == ["main", "sec"]
    assert '<svg class="sb-wires" viewBox="0 0 243 173"' in h1
    for k in "abcd":
        assert f"/api/brand/logo-wire-{k}.webp?v=" in h1
        assert f'class="sb-w sb-w{k}"' in h1
    ids1 = re.findall(r'<mask id="([^"]+)"', h1)
    ids2 = re.findall(r'<mask id="([^"]+)"', h2)
    assert len(ids1) == 4 and len(set(ids1)) == 4
    assert not set(ids1) & set(ids2)                    # два лого на странице — свои маски
    for mid in ids1:
        assert f'mask="url(#{mid})"' in h1
    assert 'id="xa"' in brand.logo_html(40, variant="retract", uid="x")
    # статичный «retract» = обычные слои (нечего втягивать)
    st = brand.logo_html(40, variant="retract", animated=False)
    assert "sb-wires" not in st and "siha-brand--static" in st
    try:
        brand.logo_html(40, variant="spin")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown variant must raise")


def test_icon_html():
    h = brand.icon_html(38)
    assert 'src="/api/brand/sv-shield.webp?v=' in h            # щит SV — единый знак
    assert 'width="38" height="38"' in h and 'aria-hidden="true"' in h
    assert 'alt="SihaVPN"' in brand.icon_html(38, label="SihaVPN")
    assert brand.MARKS == {"sv": "sv-shield.webp"}
    try:
        brand.icon_html(10, mark="vs")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown mark must raise")


def test_icon_pulse_in_phone_mock():
    # Щит в телефоне «дышит»: свечение (размытая копия) плавно появляется/гаснет, щит чуть
    # увеличивается; анимируются только transform/opacity; reduced-motion — статика.
    h = brand.icon_html(84, pulse=True)
    assert h.startswith('<span class="sv-pulse" style="width:84px;height:84px;--sv-blur:7px">')
    assert h.count("sv-shield.webp") == 2 and 'class="sv-glow"' in h and 'class="sv-mark"' in h
    assert "sv-pulse" not in brand.icon_html(84)                    # по умолчанию — просто картинка
    css = brand.icon_css()
    assert f"animation:svBreath {brand.PULSE_SEC:g}s ease-in-out infinite" in css
    assert "@keyframes svBreath{0%,100%{transform:scale(1)}50%{transform:scale(1.05)}}" in css
    # противофаза: свечение максимально, когда щит обычного размера, к пику scale гаснет
    assert "@keyframes svGlow{0%,100%{opacity:0.85}50%{opacity:0}}" in css
    assert brand.PULSE_SEC == 6.0                                   # медленно (владелец)
    assert "@media (prefers-reduced-motion:reduce){.sv-pulse,.sv-pulse .sv-glow{animation:none}}" in css
    assert css in w._LOGO_STYLE                                     # стиль есть на страницах
    from stores import landing_store
    hero = w._landing_sections_html(landing_store.load(), [], [], "https://t.me/bot")
    assert 'class="sv-pulse"' in hero


def test_favicon_svg_is_self_contained():
    svg = brand.favicon_svg()
    # SVG-как-картинка не грузит внешние ресурсы → PNG только data URI.
    assert svg and 'href="data:image/png;base64,' in svg and "/api/" not in svg


def test_pages_use_brand():
    page = w._doc_page(title="Тарифы", body="<p>y</p>")
    assert 'class="siha-brand"' in page
    assert "/api/brand/favicon-32.png?v=" in page
    assert "@keyframes siha-brandSec" in page
    assert "/logo.png?v=3" not in page and "sihaGlow" not in page
    assert "/api/brand/favicon-32.png?v=" in w._TGAPP_LOADER_HTML
    assert "__FAVICON_LINKS__" not in w._TGAPP_LOADER_HTML


def test_brand_routes():
    ok = w._brand_file_response("logo-sec.webp")
    assert ok.status_code == 200 and ok.media_type == "image/webp"
    assert w._brand_file_response("../core/config.py").status_code == 404
    ico = asyncio.run(w.favicon_ico())
    assert ico.status_code == 200 and ico.media_type == "image/x-icon"
    logo = asyncio.run(w.site_logo())
    assert logo.status_code == 200 and str(logo.path).endswith("logo-256.png")
    svg = asyncio.run(w.favicon_svg())
    assert svg.status_code == 200 and svg.media_type == "image/svg+xml"


def test_landing_phone_mock_brand_and_servers():
    # Телефон-макет hero: лого с втягиванием цепей, щит siha, 5 серверов с SVG-флагами.
    from stores import landing_store
    html = w._landing_sections_html(landing_store.load(), [], [], "https://t.me/bot")
    assert "sb-wires" in html and "sv-shield.webp" in html
    assert "logo-wide-main.webp" in html                        # «SIHA VPN / SECURE»
    for code, name, lo, hi in w._HERO_SERVERS:
        assert f'id="ping-{code}"' in html and name in html
        assert w._flag_svg(code).startswith("<span")              # SVG, не эмодзи
        assert f"set('ping-{code}',r({lo},{hi}));" in w._LANDING_JS
    codes = {c: (lo, hi) for c, _n, lo, hi in w._HERO_SERVERS}
    assert codes["fr"] == (110, 140) and codes["fi"] == (95, 115)
    assert w._flag_svg("xx") == ""
    # ≥150 мс — жёлтым, остальные зелёным
    rows = w._hero_server_rows()
    assert 'id="ping-us" class="text-yellow-400"' in rows
    assert 'id="ping-fi" class="text-green-400"' in rows


def test_logo_stretch_keeps_height():
    # Шапки: лого длиннее в 1.5 раза, высота та же (растяжение только по ширине).
    h = brand.logo_html(44, height_sm=52, stretch=1.5)
    assert "--sb-h:44px;--sb-hs:52px;--sb-a:2.1069" in h
    assert 'width="93" height="44"' in h                    # 44 × 1.4046 × 1.5
    assert "--sb-a:1.4046" in brand.logo_html(44)           # без растяжения — пропорция кадра
    css = brand.logo_css()
    assert "width:calc(var(--sb-c) * var(--sb-a,1.4046))" in css
    assert "perspective(calc(var(--sb-c) * var(--sb-pk,3.02)))" in css


def test_phone_logo_starts_half_period_later():
    # Шапка и лого в телефоне-макете анимируются НЕ одновременно: телефон — на полцикла позже.
    assert brand.PHONE_DELAY_SEC == brand.DELAY_SEC + brand.PERIOD_SEC / 2 == 16
    h = brand.logo_html(30, variant="retract", layout="wide", delay=brand.PHONE_DELAY_SEC)
    assert ";--sb-dl:16s" in h
    assert "--sb-dl" not in brand.header_logo_html()                 # шапка — дефолт 1 с
    from stores import landing_store
    hero = w._landing_sections_html(landing_store.load(), [], [], "https://t.me/bot")
    assert "--sb-dl:16s" in hero


def test_tgapp_loader_logo_centered_with_text():
    # Лоадер Mini App: тот же анимированный лого, что в шапке, над «Открываем личный
    # кабинет…»; лого+текст — один блок, его центр (верх лого … низ текста) по центру экрана.
    html = w._TGAPP_LOADER_HTML
    assert "__LOGO_STYLE__" not in html and "__LOADER_LOGO__" not in html
    assert w._LOGO_STYLE in html                                    # стиль лого подключён
    logo = brand.loader_logo_html()
    assert logo == brand.logo_html(72, stretch=brand.HEADER_STRETCH, delay=0.2)
    assert ";--sb-dl:0.2s" in logo and 'class="siha-brand"' in logo
    block = ('<div style="display:flex;flex-direction:column;align-items:center;'
             'justify-content:center;gap:16px;min-height:100vh;min-height:100dvh;')
    assert block in html
    i = html.index(block)
    assert html.index(logo, i) < html.index("Открываем личный кабинет…", i)   # лого НАД текстом


def test_header_logo_is_single_source():
    # Шапки лендинга/документов/ЛК — одни размеры (44/52 px, ×1.8 по ширине) из brand.
    assert brand.header_logo_html() == brand.logo_html(44, height_sm=52, stretch=1.8)
    assert brand.header_logo_html(sm=False) == brand.logo_html(44, stretch=1.8)
    assert "--sb-a:2.5283" in brand.header_logo_html()      # 1.4046 × 1.8
    page = w._doc_page(title="Тарифы", body="<p>y</p>")
    assert "--sb-h:44px;--sb-hs:52px;--sb-a:2.5283" in page


def test_header_layers_sharp_on_retina():
    # Регресс «SECURE размыто, во время круга чётко» (ноя-2026): слои шапки лежали 169 px
    # в ширину, а растянутая шапка на ретине — до ~400 px → браузер растягивал их в 2+ раза.
    # Слой шапки не должен растягиваться браузером даже на DPR 3 и десктопной высоте.
    import pytest
    Image = pytest.importorskip("PIL.Image")
    need = brand.HEADER_H_SM * brand.LOGO_ASPECT * brand.HEADER_STRETCH * brand.MAX_DPR
    for name in brand.HEADER_LAYERS:
        with Image.open(brand.asset_path(name)) as im:
            wd, ht = im.size
        assert wd >= need, (name, wd, round(need))
        assert abs(wd / ht - brand.LOGO_ASPECT) < 0.01, name           # кадр 243×173
    assert "logo-sec.webp" in brand.HEADER_LAYERS


def test_logo_wide_layout():
    # Телефон-макет: «SIHA VPN» в одну строку + SECURE ниже; дорожки/SECURE — те же слои
    # кадра 243×173, сдвинутые в широкий кадр 430×116 (маски едут вместе с группой).
    h = brand.logo_html(30, variant="retract", layout="wide", uid="w")
    assert 'src="/api/brand/logo-wide-main.webp?v=' in h
    assert '<svg class="sb-wires" viewBox="0 0 430 116"' in h
    for k, grp in brand.WIRE_GROUP.items():
        dx, dy = brand.WIDE_PLACE[grp]
        img = "logo-wire-d-wide.webp" if k == "d" else f"logo-wire-{k}.webp"   # d дорисована до SECURE
        assert f'<g transform="translate({dx} {dy})"><image href="/api/brand/{img}' in h
        assert f'mask="url(#w{k})"' in h
    assert f'class="sb-w sb-wdw" d="{brand.WIRE_D_WIDE[2]}"' in h
    sx, sy = brand.WIDE_PLACE["sec"]
    assert 'class="sb-sec" src="/api/brand/logo-sec.webp?v=' in h
    assert f'left:{sx / 430 * 100:.3f}%;top:{sy / 116 * 100:.3f}%;width:56.512%;height:149.138%' in h
    assert "--sb-a:3.7069" in h and "--sb-pk:4.504" in h    # SECURE крутится как в «stacked»
    # статика/reduce-motion той же раскладки — слои tr/bl на своих местах
    st = brand.logo_html(30, layout="wide", animated=False)
    for layer, img in (("tr", "logo-tr.webp"), ("bl", "logo-bl-wide.webp")):
        x, y = brand.WIDE_PLACE[layer]
        assert f'class="sb-{layer}" src="/api/brand/{img}' in st
        assert f'left:{x / 430 * 100:.3f}%;top:{y / 116 * 100:.3f}%' in st
    try:
        brand.logo_html(30, layout="grid")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown layout must raise")


def test_wide_place_inside_frame():
    # Видимое содержимое сдвинутых слоёв (bbox из исходного кадра) лежит в широком кадре.
    content = {"tr": (87, 10, 233, 78), "bl": (13, 92, 157, 162), "sec": (60, 131, 183, 152)}
    for layer, (x0, y0, x1, y1) in content.items():
        dx, dy = brand.WIDE_PLACE[layer]
        assert 0 <= x0 + dx and x1 + dx <= brand.WIDE_W, layer
        assert 0 <= y0 + dy and y1 + dy <= brand.WIDE_H, layer


def test_wire_d_wide_extends_original():
    # Дорисованная d = исходная осевая до конца + горизонталь; длина сходится.
    pin, length, d = brand.WIRE_D_WIDE
    pts = _poly(d)
    assert pin == brand.WIRES["d"][0] and pts[0] == pin
    assert pts[-1][0] > _poly(brand.WIRES["d"][2])[-1][0] + 50        # заметно длиннее исходной
    real = sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
    assert abs(real - length) < 0.2
    # Пропорции как у верхней пары (владелец, ноя-2026): внутренняя цепь короче внешней —
    # d не доходит до конца c настолько же, насколько b не доходит до конца a.
    end = {k: _poly(brand.WIRES[k][2])[-1][0] for k in "abc"}
    assert abs((end["c"] - pts[-1][0]) - (end["b"] - end["a"])) < 3
    # конец — до SECURE в широкой раскладке (SECURE начинается с x≈60 своего кадра)
    sx = brand.WIDE_PLACE["sec"][0] + 60 - brand.WIDE_PLACE["bl"][0]
    assert pts[-1][0] < sx
    css = brand.wires_css()
    assert "animation:siha-brandWdw 30s infinite var(--sb-dl,1s)" in css
    assert f"stroke-dashoffset:{length:g}" in css


def test_bl_ext_clip_hides_extension_at_rest():
    # Продолжение d в шапках обрезано неподвижной границей у конца исходной d.
    css = brand.logo_css()
    right = (brand.FRAME_W - brand.BL_EXT_CLIP_X) / brand.FRAME_W * 100
    assert f"clip-path:inset(0 {right:.3f}% 0 0)" in css
    assert 54 <= brand.BL_EXT_CLIP_X <= 56                          # конец d ≈ x 54
    assert "sb-blx" not in brand.logo_html(40, animated=False)        # статике не нужно
