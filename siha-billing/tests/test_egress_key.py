"""Тесты egress-ключа: детерминированная деривация из SERVERS_FERNET_KEY (ничего не
хранится/не генерится), формат OpenSSH, строка authorized_keys для бека."""
from stores import egress_key as egk

_FK = "zB6k5Qw9rS1tU3vW5xY7aC9eF1hJ3kL5mN7pR9sT1u="   # фейк Fernet-ключ (не секрет, тестовый)


def test_public_deterministic_and_format():
    p1 = egk.egress_public_openssh(_FK)
    p2 = egk.egress_public_openssh(_FK)
    assert p1 == p2                                  # детерминизм (один ключ на сеть, стабилен)
    assert p1.startswith("ssh-ed25519 ") and p1.endswith(" egress@siha")


def test_private_is_openssh_and_matches_public():
    priv = egk.egress_private_openssh(_FK)
    assert priv.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    # публичный, выведенный ИЗ приватного, == egress_public_openssh (ключи согласованы)
    from cryptography.hazmat.primitives import serialization as ser
    k = ser.load_ssh_private_key(priv.encode(), password=None)
    pub = k.public_key().public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH).decode()
    assert egk.egress_public_openssh(_FK).startswith(pub)


def test_bek_authorized_line():
    line = egk.bek_authorized_line(_FK, agent_path="/opt/x/node-agent.sh")
    assert line.startswith('command="/opt/x/node-agent.sh"')
    assert "no-port-forwarding" in line and "no-pty" in line
    assert line.endswith(egk.egress_public_openssh(_FK))   # оканчивается публичным ключом


def test_different_fernet_different_key():
    a = egk.egress_public_openssh(_FK)
    b = egk.egress_public_openssh(_FK[:-2] + "Z=")        # другой материал → другой ключ
    assert a and b and a != b


def test_empty_fernet_returns_empty():
    assert egk.egress_public_openssh("") == ""
    assert egk.egress_private_openssh("") == ""
    assert egk.bek_authorized_line("") == ""
    assert egk.egress_public_openssh(None) == ""         # type: ignore[arg-type]
