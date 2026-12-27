"""Тесты чистой сборки master-nginx real_ip-сниппета (stores/master_realip).
Сеть/nginx/БД не нужны — build_real_ip_conf чистая (боевой sync зовёт ЕЁ)."""
from stores import master_realip as mr


def test_build_basic_nodes_plus_loopback_and_directives():
    conf = mr.build_real_ip_conf(["1.1.1.1", "2.2.2.2"])
    assert "set_real_ip_from 1.1.1.1;" in conf
    assert "set_real_ip_from 2.2.2.2;" in conf
    assert "set_real_ip_from 127.0.0.1;" in conf        # loopback по умолчанию
    assert "set_real_ip_from ::1;" in conf
    assert "real_ip_header X-Forwarded-For;" in conf
    assert "real_ip_recursive on;" in conf
    assert conf.startswith("# AUTO-GENERATED")


def test_build_dedup_and_order_preserved():
    conf = mr.build_real_ip_conf(["1.1.1.1", "2.2.2.2", "1.1.1.1"])
    lines = [ln for ln in conf.splitlines() if ln.startswith("set_real_ip_from")]
    # порядок сохранён, дубль 1.1.1.1 схлопнут, loopback в конце
    assert lines == ["set_real_ip_from 1.1.1.1;", "set_real_ip_from 2.2.2.2;",
                     "set_real_ip_from 127.0.0.1;", "set_real_ip_from ::1;"]


def test_build_skips_invalid_ips():
    conf = mr.build_real_ip_conf(["1.1.1.1", "not-an-ip", "", "node.example.com", "10.0.0.1"])
    assert "set_real_ip_from 1.1.1.1;" in conf
    assert "set_real_ip_from 10.0.0.1;" in conf
    assert "not-an-ip" not in conf and "node.example.com" not in conf


def test_build_no_directives_when_off():
    conf = mr.build_real_ip_conf(["1.1.1.1"], emit_directives=False)
    assert "set_real_ip_from 1.1.1.1;" in conf
    assert "real_ip_header" not in conf and "real_ip_recursive" not in conf


def test_build_custom_extra_trusted():
    conf = mr.build_real_ip_conf(["1.1.1.1"], extra_trusted=())
    assert "127.0.0.1" not in conf and "::1" not in conf   # loopback отключён
    assert "set_real_ip_from 1.1.1.1;" in conf


def test_node_trusted_ips_host_and_bek():
    servers = [
        {"is_active": True, "host": "1.1.1.1", "bek_host": "9.9.9.9"},   # нода + её бек
        {"is_active": True, "host": "2.2.2.2", "bek_host": ""},          # нода без бека
        {"is_active": False, "host": "3.3.3.3", "bek_host": "8.8.8.8"},  # выключена → пропуск
        {"is_active": True, "host": "1.1.1.1", "bek_host": "9.9.9.9"},   # дубли схлопнуть
        {"is_active": True, "host": "node.example.com", "bek_host": "nope"},  # не-IP → пропуск
    ]
    out = mr.node_trusted_ips(servers)
    assert out == ["1.1.1.1", "9.9.9.9", "2.2.2.2"]   # host перед bek, дедуп, выключ./не-IP выпали


def test_node_trusted_ips_empty():
    assert mr.node_trusted_ips([]) == []
    assert mr.node_trusted_ips(None) == []
