"""Тесты чистого билдера master-блока edge-домена (stores/edge_master)."""
from stores import edge_master as em


def test_master_block_sub_path_location():
    conf = em.build_master_server_block(
        "hrump.cfd", purpose="sub", sub_path="b4dcf197",
        fullchain="/etc/letsencrypt/live/hrump.cfd/fullchain.pem",
        privkey="/etc/letsencrypt/live/hrump.cfd/privkey.pem")
    assert "server_name hrump.cfd;" in conf
    assert "location /b4dcf197/ {" in conf          # sub → путь подписки
    assert "proxy_pass http://127.0.0.1:8000;" in conf
    assert "/etc/letsencrypt/live/hrump.cfd/fullchain.pem" in conf
    assert "proxy_set_header Host $host;" in conf


def test_master_block_site_root_location():
    conf = em.build_master_server_block(
        "tg.example.com", purpose="tg_app", sub_path="b4dcf197",
        fullchain="/c/fc.pem", privkey="/c/pk.pem", upstream="127.0.0.1:9000")
    assert "location / {" in conf                   # tg_app → корень
    assert "proxy_pass http://127.0.0.1:9000;" in conf
    assert "server_name tg.example.com;" in conf


def test_master_block_no_admin_location():
    # админку на новых доменах НЕ проксируем (только на sihavpn.site)
    conf = em.build_master_server_block(
        "sub1.example.com", purpose="sub", sub_path="abcd1234",
        fullchain="/c/fc.pem", privkey="/c/pk.pem")
    assert "/admin" not in conf
    assert ":8001" not in conf                      # не на sihaadmin


def test_master_block_normalizes_domain():
    conf = em.build_master_server_block(
        "HRUMP.CFD", purpose="sub", sub_path="abcd1234",
        fullchain="/c/fc.pem", privkey="/c/pk.pem")
    assert "server_name hrump.cfd;" in conf


def test_master_conf_path():
    assert em.master_conf_path("hrump.cfd") == "/etc/nginx/conf.d/edge-master-hrump.cfd.conf"


def test_deploy_paths():
    # url_path из пути APPAZ_PUBLISH_BASE_URL, dir из APPAZ_PUBLISH_DIR_BASE
    up, dd = em.deploy_paths("https://stability.sihavpn.site/appaz-deploy", "/var/www/appaz-deploy")
    assert up == "/appaz-deploy/" and dd == "/var/www/appaz-deploy/"
    # нестандартный путь — берётся как есть
    up2, _ = em.deploy_paths("https://h/custom-dir", "/srv/x")
    assert up2 == "/custom-dir/"
    # пустой base → дефолт /appaz-deploy/; пустой dir → дефолт /var/www/appaz-deploy/
    up3, dd3 = em.deploy_paths("", "")
    assert up3 == "/appaz-deploy/" and dd3 == "/var/www/appaz-deploy/"


def test_deploy_static_location():
    loc = em.deploy_static_location("/appaz-deploy/", "/var/www/appaz-deploy")
    assert "location /appaz-deploy/ {" in loc
    assert "alias /var/www/appaz-deploy/;" in loc        # статика, со слэшем
    assert "limit_except GET HEAD { deny all; }" in loc  # только чтение
    assert 'add_header Cache-Control "no-store";' in loc


def test_master_block_site_serves_appaz_deploy():
    # site-домен (deploy-домен для бека) → location / → sihaweb + СТАТИКА /appaz-deploy/
    conf = em.build_master_server_block(
        "node.sihavpn.site", purpose="site", sub_path="b4dcf197",
        fullchain="/etc/letsencrypt/live/node.sihavpn.site/fullchain.pem",
        privkey="/etc/letsencrypt/live/node.sihavpn.site/privkey.pem",
        deploy_url_path="/appaz-deploy/", deploy_dir="/var/www/appaz-deploy")
    assert "server_name node.sihavpn.site;" in conf
    assert "location / {" in conf                          # корень → sihaweb
    assert "location /appaz-deploy/ {" in conf             # bootstrap-тарбол (статика)
    assert "alias /var/www/appaz-deploy/;" in conf
    assert "proxy_pass http://127.0.0.1:8000;" in conf


def test_master_block_non_site_no_appaz_deploy():
    # sub-домен с теми же deploy-параметрами → /appaz-deploy НЕ добавляем (гейт на site)
    conf = em.build_master_server_block(
        "hrump.cfd", purpose="sub", sub_path="b4dcf197",
        fullchain="/c/fc.pem", privkey="/c/pk.pem",
        deploy_url_path="/appaz-deploy/", deploy_dir="/var/www/appaz-deploy")
    assert "location /appaz-deploy/" not in conf
    # site БЕЗ deploy-параметров (легаси-вызов) → тоже не добавляем (обр. совместимость)
    conf2 = em.build_master_server_block(
        "x.example.com", purpose="site", sub_path="b4dcf197",
        fullchain="/c/fc.pem", privkey="/c/pk.pem")
    assert "location /appaz-deploy/" not in conf2


def test_bad_sub_path_falls_back_to_legacy():
    # невалидный SUB_PATH → легаси /sub/ (как proxy_location)
    conf = em.build_master_server_block(
        "d.example.com", purpose="sub", sub_path="bad",
        fullchain="/c/fc.pem", privkey="/c/pk.pem")
    assert "location /sub/ {" in conf


def test_master_block_serve_lk_adds_cabinet_routes():
    conf = em.build_master_server_block(
        "hrump.cfd", purpose="sub", sub_path="b4dcf197",
        fullchain="/c/fullchain.pem", privkey="/c/privkey.pem", serve_lk=True)
    assert "location /b4dcf197/ {" in conf
    assert "location /auth/ {" in conf
    assert "location /cabinet {" in conf
    assert "location /api/ {" in conf
    assert "location / {" not in conf          # лендинг НЕ проксируем на мастере
    assert "location /admin" not in conf
    assert "proxy_pass http://127.0.0.1:8000;" in conf


def test_master_block_no_lk_single_location():
    """На домене без ЛК публикуется РОВНО один путь — подписка.

    Было `conf.count("location ") == 1`. Аудит дек-2026 добавил в шаблон
    ЗАКРЫВАЮЩИЙ блок `location = /metrics { return 404; }` (метрики
    VictoriaMetrics снаружи не нужны), и счётчик стал 2 — хотя блок не публикует
    ничего нового, а наоборот прячет. Поэтому проверяем смысл, а не число строк:
    проксируемых путей по-прежнему один, кабинет/авторизация/API отсутствуют.
    """
    conf = em.build_master_server_block(
        "hrump.cfd", purpose="sub", sub_path="b4dcf197",
        fullchain="/c/fullchain.pem", privkey="/c/privkey.pem", serve_lk=False)
    assert conf.count("proxy_pass ") == 1          # ровно один проксируемый путь
    assert "location /b4dcf197/ {" in conf         # и это именно подписка
    assert "/auth/" not in conf and "/cabinet" not in conf
    assert "location = /metrics {" in conf         # метрики закрыты (exact-match)
    assert "return 404;" in conf


# ── is_master_primary_domain: НЕ раскатывать edge-блок главного домена на мастер ──
def test_is_master_primary_domain_matches_main_and_www():
    # главный домен и его www — затенили бы основной блок мастера → True
    assert em.is_master_primary_domain("sihavpn.site", "sihavpn.site") is True
    assert em.is_master_primary_domain("www.sihavpn.site", "sihavpn.site") is True
    assert em.is_master_primary_domain("SihaVPN.Site", "sihavpn.site") is True  # регистр
    assert em.is_master_primary_domain("https://sihavpn.site/", "sihavpn.site") is True
    # MAIN_DOMAIN задан как www.* — голый тоже матчим
    assert em.is_master_primary_domain("sihavpn.site", "www.sihavpn.site") is True


def test_is_master_primary_domain_other_domains_false():
    # посторонние edge-домены раскатывать на мастер МОЖНО → False
    assert em.is_master_primary_domain("hrump.cfd", "sihavpn.site") is False
    assert em.is_master_primary_domain("sub.sihavpn.site", "sihavpn.site") is False  # поддомен ≠ главный
    assert em.is_master_primary_domain("notsihavpn.site", "sihavpn.site") is False
    # пустые входы не матчат (иначе заблокировали бы всё)
    assert em.is_master_primary_domain("hrump.cfd", "") is False
    assert em.is_master_primary_domain("", "sihavpn.site") is False


# ── conflict_in_nginx_test: второй рубеж — откат при затенении (nginx -t rc 0 + warning) ──
def test_conflict_in_nginx_test_detects_our_domain():
    out = ('2026/11/01 00:16:28 [warn] 2019391#0: conflicting server name '
           '"sihavpn.site" on 0.0.0.0:443, ignored\n'
           'nginx: configuration file /etc/nginx/nginx.conf test is successful\n')
    assert em.conflict_in_nginx_test(out, "sihavpn.site") is True
    assert em.conflict_in_nginx_test(out, "SihaVPN.Site") is True       # нормализация
    # конфликт по ДРУГОМУ домену — не наш, не откатываем
    assert em.conflict_in_nginx_test(out, "hrump.cfd") is False


def test_conflict_in_nginx_test_clean_output_false():
    clean = ('nginx: the configuration file /etc/nginx/nginx.conf syntax is ok\n'
             'nginx: configuration file /etc/nginx/nginx.conf test is successful\n')
    assert em.conflict_in_nginx_test(clean, "hrump.cfd") is False
    assert em.conflict_in_nginx_test("", "hrump.cfd") is False
    assert em.conflict_in_nginx_test(clean, "") is False
