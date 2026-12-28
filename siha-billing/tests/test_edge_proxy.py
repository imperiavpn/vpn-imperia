"""Чистая сборка nginx server-блока edge-домена (LIVE-INFRA раскатка). Тест=бой."""
from __future__ import annotations

from stores import edge_proxy as ep


def test_paths():
    assert ep.edge_cert_dir("CDN1.Siha.One") == "/etc/ssl/edge/cdn1.siha.one"
    assert ep.edge_conf_path("cdn1.siha.one") == "/etc/nginx/conf.d/edge-cdn1.siha.one.conf"
    fc, key = ep.edge_cert_files("cdn1.siha.one")
    assert fc == "/etc/ssl/edge/cdn1.siha.one/cert.crt"
    assert key == "/etc/ssl/edge/cdn1.siha.one/private.key"


def test_proxy_location():
    assert ep.proxy_location("site", "") == "/"
    assert ep.proxy_location("tg_app", "anything") == "/"
    assert ep.proxy_location("sub", "Ab3xK9m2") == "/Ab3xK9m2/"      # 8 букв/цифр
    assert ep.proxy_location("cdn", "Ab3xK9m2") == "/Ab3xK9m2/"
    assert ep.proxy_location("sub", "") == "/sub/"                   # фолбэк на легаси
    assert ep.proxy_location("sub", "short") == "/sub/"             # не 8 символов → легаси


def test_master_host():
    assert ep._master_host("https://1.2.3.4") == "1.2.3.4"
    assert ep._master_host("1.2.3.4:8443") == "1.2.3.4:8443"
    assert ep._master_host("https://master.siha.one/x") == "master.siha.one"


def test_valid_master_addr():
    assert ep.valid_master_addr("1.2.3.4")
    assert ep.valid_master_addr("master.siha.one")
    assert ep.valid_master_addr("1.2.3.4:8443")
    assert not ep.valid_master_addr("")
    assert not ep.valid_master_addr("has space")


def test_build_block_site():
    blk = ep.build_edge_server_block("sihavpn.site", purpose="site", sub_path="",
                                     master_addr="1.2.3.4")
    assert "server_name sihavpn.site;" in blk
    assert "ssl_certificate     /etc/ssl/edge/sihavpn.site/cert.crt;" in blk
    assert "ssl_certificate_key /etc/ssl/edge/sihavpn.site/private.key;" in blk
    assert "location / {" in blk
    assert "proxy_pass https://1.2.3.4;" in blk
    assert "proxy_set_header Host sihavpn.site;" in blk
    # listen БЕЗ default_server (чтобы матчился по SNI, а не ловил всё подряд)
    assert "listen 443 ssl;" in blk
    assert "default_server" not in blk.replace(
        "маскировочным default_server", "")   # игнорируем упоминание в комментарии


def test_build_block_sub_uses_sub_path():
    blk = ep.build_edge_server_block("s.siha.one", purpose="sub", sub_path="Ab3xK9m2",
                                     master_addr="master.siha.one")
    assert "location /Ab3xK9m2/ {" in blk
    assert "proxy_pass https://master.siha.one;" in blk
    assert "proxy_set_header Host s.siha.one;" in blk


def test_master_cert_paths():
    # дефолт — certbot /etc/letsencrypt/live/<domain>/
    fc, key = ep.master_cert_paths("s.siha.one")
    assert fc == "/etc/letsencrypt/live/s.siha.one/fullchain.pem"
    assert key == "/etc/letsencrypt/live/s.siha.one/privkey.pem"
    # пер-домен master_cert_dir (суффикс -0001) важнее
    fc2, key2 = ep.master_cert_paths("sihavpn.site",
                                     master_cert_dir="/etc/letsencrypt/live/sihavpn.site-0001")
    assert fc2 == "/etc/letsencrypt/live/sihavpn.site-0001/fullchain.pem"
    assert key2 == "/etc/letsencrypt/live/sihavpn.site-0001/privkey.pem"


def test_deploy_ok():
    assert ep.deploy_ok("sihavpn.site", "1.2.3.4", "site") == (True, "")
    ok, msg = ep.deploy_ok("bad domain", "1.2.3.4", "site")
    assert not ok and "дом" in msg.lower()
    ok, msg = ep.deploy_ok("sihavpn.site", "", "site")
    assert not ok and "мастер" in msg.lower()
    ok, msg = ep.deploy_ok("sihavpn.site", "1.2.3.4", "weird")
    assert not ok and "назнач" in msg.lower()


# ── serve_lk: маршруты ЛК поверх назначения домена (ссылка ЛК через edge-домен) ──
def test_proxy_locations_sub_without_lk_is_single():
    assert ep.proxy_locations("sub", "b4dcf197", serve_lk=False) == ["/b4dcf197/"]


def test_proxy_locations_sub_with_lk_adds_cabinet_routes():
    locs = ep.proxy_locations("sub", "b4dcf197", serve_lk=True)
    assert locs == ["/b4dcf197/", "/auth/", "/cabinet", "/api/"]


def test_proxy_locations_site_with_lk_stays_root():
    # site уже проксирует '/' (кабинет покрыт) → serve_lk ничего не добавляет
    assert ep.proxy_locations("site", "b4dcf197", serve_lk=True) == ["/"]


def test_render_locations_single_matches_legacy_shape():
    body = "        proxy_pass http://x;\n        proxy_read_timeout 120s;"
    out = ep.render_locations(["/sub/"], body)
    assert out == "    location /sub/ {\n" + body + "\n    }"
    assert "\n\n" not in out   # один блок — без разделителя


def test_render_locations_multi_joined_by_blank_line():
    out = ep.render_locations(["/a/", "/b/"], "        x;")
    assert out == "    location /a/ {\n        x;\n    }\n\n    location /b/ {\n        x;\n    }"


def test_build_edge_block_serve_lk_has_cabinet_not_landing():
    blk = ep.build_edge_server_block(
        "hrump.cfd", purpose="sub", sub_path="b4dcf197",
        master_addr="stability.sihavpn.site", serve_lk=True)
    assert "location /b4dcf197/ {" in blk
    assert "location /auth/ {" in blk
    assert "location /cabinet {" in blk
    assert "location /api/ {" in blk
    assert "location / {" not in blk          # лендинг НЕ проксируем
    assert "location /admin" not in blk        # админку НЕ проксируем


def test_build_edge_block_no_lk_with_route_probe():
    blk = ep.build_edge_server_block(
        "hrump.cfd", purpose="sub", sub_path="b4dcf197",
        master_addr="stability.sihavpn.site", serve_lk=False)
    assert blk.count("location /") == 1
    assert "location ~* ^/(admin|api/admin|grafana)" in blk
    assert "appaz-vpn[.]tar[.]gz" in blk and "bootstrap[.]sh" in blk
    assert "limit_except GET" in blk and "access_log off;" in blk
    assert "location = /.well-known/imperia-edge-check {" in blk
    assert "proxy_ssl_verify on;" in blk
    assert "location /b4dcf197/ {" in blk
    assert "/auth/" not in blk and "/cabinet" not in blk
