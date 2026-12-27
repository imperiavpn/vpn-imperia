"""Egress-ключ (мастер→exit→бек) — ДЕРИВИТСЯ из уже существующего `SERVERS_FERNET_KEY`
(HKDF-SHA256 с домен-сепарацией), поэтому НИЧЕГО не хранится, не генерится и не плодит
новых секретов/сущностей. Один детерминированный ed25519 на всю сеть:
  • ПРИВАТНЫЙ — мастер раздаёт на exit'ы глаголом `install-egress-key` (чтобы exit ходил
    SSH на беки; IP бека заблокирован для мастера напрямую);
  • ПУБЛИЧНЫЙ — ставится на БЕК в authorized_keys с forced-command → node-agent.

Любой exit рулит любым беком (ключ один) → смена exit НЕ требует перевыпуска. Всё в
админке: кнопка только ПОКАЗЫВАЕТ публичный ключ + строку для бека (приватный не светим).
Чистый модуль (тест=бой) — крипто детерминирована, сеть/БД не трогает.
"""
from __future__ import annotations

from cryptography.hazmat.primitives import hashes as _hashes
from cryptography.hazmat.primitives import serialization as _ser
from cryptography.hazmat.primitives.asymmetric import ed25519 as _ed
from cryptography.hazmat.primitives.kdf.hkdf import HKDF as _HKDF

_INFO = b"siha-egress-ssh-v1"          # домен-сепарация HKDF (не пересекается с др. применениями)
_COMMENT = "egress@siha"
# Путь node-agent на БЕКЕ (из appaz-тарбола) для forced-command строки authorized_keys.
DEFAULT_AGENT_PATH = "/opt/vpn-billing/appaz-vpn/deploy/node-agent.sh"


def _derive(fernet_key: str) -> _ed.Ed25519PrivateKey | None:
    """ed25519 из материала `fernet_key` через HKDF (детерминированно). Пусто → None."""
    if not fernet_key:
        return None
    seed = _HKDF(algorithm=_hashes.SHA256(), length=32, salt=None,
                 info=_INFO).derive(fernet_key.encode("utf-8"))
    return _ed.Ed25519PrivateKey.from_private_bytes(seed)


def egress_private_openssh(fernet_key: str) -> str:
    """Приватный egress-ключ в формате OpenSSH (для install-egress-key на exit). Пусто → ''."""
    k = _derive(fernet_key)
    if k is None:
        return ""
    return k.private_bytes(_ser.Encoding.PEM, _ser.PrivateFormat.OpenSSH,
                           _ser.NoEncryption()).decode("ascii")


def egress_public_openssh(fernet_key: str) -> str:
    """Публичный egress-ключ `ssh-ed25519 AAAA… egress@siha` (на бек/показ). Пусто → ''."""
    k = _derive(fernet_key)
    if k is None:
        return ""
    raw = k.public_key().public_bytes(
        _ser.Encoding.OpenSSH, _ser.PublicFormat.OpenSSH).decode("ascii")
    return f"{raw} {_COMMENT}"


def bek_authorized_line(fernet_key: str, agent_path: str = DEFAULT_AGENT_PATH) -> str:
    """Строка для `/root/.ssh/authorized_keys` БЕКА: forced-command → node-agent (least-privilege
    — ключ умеет ТОЛЬКО звать node-agent, не произвольные команды). Пусто → ''."""
    pub = egress_public_openssh(fernet_key)
    if not pub:
        return ""
    return (f'command="{agent_path}",no-pty,no-port-forwarding,'
            f'no-X11-forwarding,no-agent-forwarding {pub}')
