"""Чистые тесты stores/node_enroll — валидация payload саморегистрации ноды. Тест=бой:
боевой хук (api/web.enroll-exit/enroll-bek) зовёт ровно parse_enroll_exit/parse_enroll_bek."""
from stores import node_enroll as ne


def test_enroll_exit_new_ok():
    ok, err, c = ne.parse_enroll_exit({
        "mode": "new", "host": "203.0.113.5", "port": "2053",
        "base_path": "/secret/", "api_token": "tok", "ssh_port": "1922"})
    assert ok and err == ""
    assert c["mode"] == "new" and c["card_id"] is None
    assert c["host"] == "203.0.113.5" and c["port"] == 2053
    assert c["base_path"] == "secret"          # слэши срезаны
    assert c["name"] == "203.0.113.5"          # имя по умолчанию = host
    assert c["ssh_port"] == 1922 and c["login"] == "admin"


def test_enroll_exit_edit_needs_card_id():
    ok, err, _ = ne.parse_enroll_exit({"mode": "edit", "host": "h", "port": 443, "api_token": "t"})
    assert not ok and "card_id" in err
    ok2, _, c2 = ne.parse_enroll_exit(
        {"mode": "edit", "card_id": "7", "host": "h", "port": 443, "api_token": "t"})
    assert ok2 and c2["card_id"] == 7


def test_enroll_exit_bad():
    assert ne.parse_enroll_exit({"mode": "x", "host": "h", "port": 1, "api_token": "t"})[0] is False
    assert ne.parse_enroll_exit({"mode": "new", "port": 1, "api_token": "t"})[0] is False   # нет host
    assert ne.parse_enroll_exit({"mode": "new", "host": "h", "port": 0, "api_token": "t"})[0] is False
    assert ne.parse_enroll_exit({"mode": "new", "host": "h", "port": 70000, "api_token": "t"})[0] is False
    assert ne.parse_enroll_exit({"mode": "new", "host": "h", "port": 443})[0] is False       # нет api_token
    assert ne.parse_enroll_exit("not dict")[0] is False


def test_enroll_bek_ok_and_bad():
    ok, err, c = ne.parse_enroll_bek({"card_id": "5", "bek_host": "198.51.100.9",
                                      "bek_ssh_port": "1922", "bek_name": "bek-fin-1"})
    assert ok and c == {"card_id": 5, "bek_host": "198.51.100.9", "bek_ssh_port": 1922,
                        "bek_name": "bek-fin-1"}
    # flag_choice у exit-парсера — только цифры (номер флага); мусор → ''
    assert ne.parse_enroll_exit({"mode": "new", "host": "h", "port": 443, "api_token": "t",
                                 "flag_choice": "3"})[2]["flag_choice"] == "3"
    assert ne.parse_enroll_exit({"mode": "new", "host": "h", "port": 443, "api_token": "t",
                                 "flag_choice": "xx"})[2]["flag_choice"] == ""
    assert ne.parse_enroll_bek({"card_id": 5, "bek_host": "h"})[2]["bek_name"] == ""
    # порт пустой/мусор → None
    assert ne.parse_enroll_bek({"card_id": 5, "bek_host": "h"})[2]["bek_ssh_port"] is None
    assert ne.parse_enroll_bek({"card_id": 0, "bek_host": "h"})[0] is False   # card_id>0
    assert ne.parse_enroll_bek({"card_id": 5})[0] is False                    # нет bek_host
    assert ne.parse_enroll_bek({"bek_host": "h"})[0] is False                 # нет card_id


def test_enroll_exit_client_host_and_extra_ips():
    # client_host + extra_ips попадают в clean (для карточки + domain_pool)
    ok, _, c = ne.parse_enroll_exit({
        "mode": "edit", "card_id": "4", "host": "1.2.3.4", "port": 443, "api_token": "t",
        "client_host": "nl.node.xyz/", "extra_ips": "1.2.3.4 5.6.7.8 10.0.0.1"})
    assert ok
    assert c["client_host"] == "nl.node.xyz"          # слэш обрезан
    assert c["extra_ips_raw"] == "1.2.3.4 5.6.7.8 10.0.0.1"
    # пусто → пустые строки (карточку не трогаем)
    _, _, c2 = ne.parse_enroll_exit({"mode": "new", "host": "h", "port": 443, "api_token": "t"})
    assert c2["client_host"] == "" and c2["extra_ips_raw"] == ""


def test_public_extra_ips_filters_private_and_excludes():
    # публичные IPv4, КРОМЕ exclude (host+bek); приватные/IPIP/loopback/IPv6 отброшены
    raw = "94.183.159.130 5.6.7.8 10.201.0.1 192.168.1.5 127.0.0.1 ::1 94.183.159.130 8.8.8.8"
    out = ne.public_extra_ips(raw, exclude=("94.183.159.130", "9.9.9.9"))
    assert out == ["5.6.7.8", "8.8.8.8"]              # host исключён, дубль схлопнут, приватные выпали
    # запятые тоже разделитель; bek исключается
    assert ne.public_extra_ips("5.6.7.8,9.9.9.9", exclude=("", "9.9.9.9")) == ["5.6.7.8"]
    assert ne.public_extra_ips("", exclude=()) == []
    assert ne.public_extra_ips("мусор not-ip", exclude=()) == []
