"""Чистые функции токенов заведения нод (2.2). Тест=бой; БД/FS не нужны."""
from __future__ import annotations

import pytest

from stores import node_tokens as nt


def test_valid_token():
    assert nt.valid_token("244e7948321370f2f9fa317e")      # 24 hex (реальный)
    assert nt.valid_token("2a1b3ea928067c54fabbb4f3")
    assert nt.valid_token("ABCDEF0123456789")              # нормализуется в lower
    assert not nt.valid_token("short")
    assert not nt.valid_token("zz1b3ea928067c54fabbb4f3")  # не hex
    assert not nt.valid_token("")
    assert not nt.valid_token("../etc/passwd")             # анти-инъекция
    assert not nt.valid_token("a" * 65)                    # слишком длинный


def test_publish_paths():
    assert nt.publish_dir("/var/www/appaz-deploy/", "abc123def456aaaa") == "/var/www/appaz-deploy/abc123def456aaaa"
    assert nt.publish_url("https://sihavpn.site/appaz-deploy", "abc123def456aaaa") == "https://sihavpn.site/appaz-deploy/abc123def456aaaa"
    assert nt.publish_script("/opt/vpn_billing/appaz-deploy/") == "/opt/vpn_billing/appaz-deploy/appaz-vpn/deploy/master/publish.sh"


def test_publish_env_enroll_on_off():
    env = nt.publish_env("244e7948321370f2f9fa317e",
                         repo_dir="/opt/vpn_billing/appaz-deploy",
                         dir_base="/var/www/appaz-deploy",
                         url_base="https://sihavpn.site/appaz-deploy",
                         enroll_ssh=True)
    assert env["REPO_DIR"] == "/opt/vpn_billing/appaz-deploy"
    assert env["PULL"] == "0"
    assert env["PUBLISH_DIR"] == "/var/www/appaz-deploy/244e7948321370f2f9fa317e"
    assert env["BASE_URL"] == "https://sihavpn.site/appaz-deploy/244e7948321370f2f9fa317e"
    assert env["PUBLISH_PUBKEY"] == "1"
    # enroll off → PUBLISH_PUBKEY=0; pull on → PULL=1
    env2 = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                          url_base="https://h/x", enroll_ssh=False, pull=True)
    assert env2["PUBLISH_PUBKEY"] == "0"
    assert env2["PULL"] == "1"


def test_publish_env_rejects_bad_token():
    with pytest.raises(ValueError):
        nt.publish_env("../evil", repo_dir="/r", dir_base="/d",
                       url_base="https://h", enroll_ssh=True)


def test_publish_env_master_api_host():
    # пусто → MASTER_API_HOST="" (нода возьмёт host из BASE_URL)
    env = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                         url_base="https://sihavpn.site/appaz-deploy", enroll_ssh=True)
    assert env["MASTER_API_HOST"] == ""
    # задан (EDGE_MASTER_ADDR) — чистим от схемы/слэша → голый host
    env2 = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                          url_base="https://sihavpn.site/appaz-deploy", enroll_ssh=True,
                          master_api_host="https://stability.sihavpn.site/")
    assert env2["MASTER_API_HOST"] == "stability.sihavpn.site"
    # голый host — как есть
    env3 = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                          url_base="https://h/x", enroll_ssh=True,
                          master_api_host="stability.sihavpn.site")
    assert env3["MASTER_API_HOST"] == "stability.sihavpn.site"


def test_merge_tokens():
    fs = ["244e7948321370f2f9fa317e", "2a1b3ea928067c54fabbb4f3", "nothex", "AAAA1111BBBB2222"]
    db = [{"token": "244e7948321370f2f9fa317e", "label": "Финляндия", "enroll_ssh": False}]
    out = nt.merge_tokens(fs, db)
    toks = {d["token"] for d in out}
    # невалидный 'nothex' выкинут; остальные есть
    assert "nothex" not in toks
    assert "244e7948321370f2f9fa317e" in toks
    assert "aaaa1111bbbb2222" in toks           # нормализован в lower
    d0 = next(d for d in out if d["token"] == "244e7948321370f2f9fa317e")
    assert d0["label"] == "Финляндия" and d0["enroll_ssh"] is False
    # токен без записи в БД → enroll_ssh=True (дефолт), label=''
    d1 = next(d for d in out if d["token"] == "2a1b3ea928067c54fabbb4f3")
    assert d1["enroll_ssh"] is True and d1["label"] == ""


def test_oneliner():
    assert nt.oneliner("https://sihavpn.site/appaz-deploy", "244e7948321370f2f9fa317e") == \
        "curl -sSL https://sihavpn.site/appaz-deploy/244e7948321370f2f9fa317e/bootstrap.sh | bash"
    with pytest.raises(ValueError):
        nt.oneliner("https://h", "bad")


def test_valid_base_url():
    # пусто → валидно (означает «глобальный APPAZ_PUBLISH_BASE_URL»)
    assert nt.valid_base_url("")
    assert nt.valid_base_url(None)
    assert nt.valid_base_url("   ")
    # нормальные базы (с путём и без, с портом)
    assert nt.valid_base_url("https://hrump.cfd/appaz-deploy")
    assert nt.valid_base_url("https://sihavpn.site")
    assert nt.valid_base_url("http://node.example.com:8443/appaz-deploy")
    # мусор/инъекции → невалидно
    assert not nt.valid_base_url("ftp://x/y")
    assert not nt.valid_base_url("hrump.cfd/appaz-deploy")        # без схемы
    assert not nt.valid_base_url("https://x/appaz;rm -rf /")      # пробел/`;`
    assert not nt.valid_base_url("https://x/" + "a" * 400)        # слишком длинно


def test_host_of():
    # host из полной базы (для MASTER_API_HOST): схема/путь/userinfo убраны
    assert nt.host_of("https://hrump.cfd/appaz-deploy") == "hrump.cfd"
    assert nt.host_of("https://sihavpn.site") == "sihavpn.site"
    assert nt.host_of("http://node.example.com:8443/appaz-deploy") == "node.example.com:8443"
    assert nt.host_of("https://user@h.example/x") == "h.example"
    assert nt.host_of("") == ""
    assert nt.host_of("  https://h/x/y  ") == "h"


def test_merge_tokens_base_url():
    fs = ["244e7948321370f2f9fa317e", "2a1b3ea928067c54fabbb4f3"]
    db = [{"token": "244e7948321370f2f9fa317e", "label": "Бек-NL",
           "enroll_ssh": True, "base_url": "https://hrump.cfd/appaz-deploy"}]
    out = nt.merge_tokens(fs, db)
    d0 = next(d for d in out if d["token"] == "244e7948321370f2f9fa317e")
    assert d0["base_url"] == "https://hrump.cfd/appaz-deploy"
    # токен без записи в БД → base_url=''
    d1 = next(d for d in out if d["token"] == "2a1b3ea928067c54fabbb4f3")
    assert d1["base_url"] == ""
