"""Часть 2 — сертификаты мастера для доменов подписки: чистые функции."""
from __future__ import annotations

import pytest

from stores import sub_cert


def test_valid_domain_ok():
    assert sub_cert.valid_domain("cdn7.example.net") == "cdn7.example.net"
    assert sub_cert.valid_domain("  CDN7.Example.NET/ ") == "cdn7.example.net"  # strip+lower
    assert sub_cert.valid_domain("https://cdn7.example.net/path") == "cdn7.example.net"  # URL→host
    assert sub_cert.valid_domain("a-b.c-d.example.com") == "a-b.c-d.example.com"


def test_valid_domain_bad():
    assert sub_cert.valid_domain("") == ""
    assert sub_cert.valid_domain("nodot") == ""           # нет точки
    assert sub_cert.valid_domain("bad host.com") == ""    # пробел
    assert sub_cert.valid_domain("under_score.com") == ""  # _
    assert sub_cert.valid_domain("-lead.com") == ""        # label с дефиса
    assert sub_cert.valid_domain("trail-.com") == ""       # label на дефис
    assert sub_cert.valid_domain("1.2.3.4") == ""          # IP (TLS TLD не буквенный)


def test_nginx_server_block_render():
    b = sub_cert.nginx_server_block("cdn7.example.net", "Ab3xK9m2", 8000)
    assert "server_name cdn7.example.net;" in b
    assert "ssl_certificate     /etc/letsencrypt/live/cdn7.example.net/fullchain.pem;" in b
    assert "location /Ab3xK9m2/ {" in b
    assert "proxy_pass http://127.0.0.1:8000;" in b
    assert "location / { return 404; }" in b


def test_nginx_server_block_custom_cert_dir():
    b = sub_cert.nginx_server_block("cdn7.example.net", "Ab3xK9m2", 8000,
                                    cert_live_dir="/opt/le/live/")
    assert "/opt/le/live/cdn7.example.net/fullchain.pem" in b


def test_nginx_server_block_validation():
    with pytest.raises(ValueError):
        sub_cert.nginx_server_block("bad host", "Ab3xK9m2", 8000)
    with pytest.raises(ValueError):
        sub_cert.nginx_server_block("cdn7.example.net", "short", 8000)  # sub_path не 8
    with pytest.raises(ValueError):
        sub_cert.nginx_server_block("cdn7.example.net", "Ab3xK9m2", 0)  # порт
