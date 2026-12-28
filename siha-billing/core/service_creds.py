"""Per-owner systemd credentials. Only the encrypted payload ever touches disk."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess

ERROR = "Хранилище системных кредов недоступно. Проверьте службу systemd-creds."
ID = re.compile(r"svc-[0-9a-f]{32}\.cred")


def directory():
    root = Path(os.environ["IMPERIA_OWNER_DIR"]) / "credentials"
    root.mkdir(mode=0o700, exist_ok=True)
    if not root.is_absolute() or root.is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError(ERROR)
    return root


def _run(operation, payload, kind, field, ref):
    if not ID.fullmatch(ref) or not re.fullmatch(r"[a-z0-9-]+", kind) or not re.fullmatch(r"\w+", field):
        raise ValueError(ERROR)
    option = "--with-key=host" if operation == "encrypt" else "--refuse-null"
    command = ["/usr/bin/systemd-creds", operation, "--user", option,
               f"--name=imperia-{kind}-{field}-{ref}", "-", "-"]
    try:
        # Never pass provider secrets in argv, the environment or exception text.
        result = subprocess.run(command, input=payload, capture_output=True, timeout=8,
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        raise ValueError(ERROR) from None
    if result.returncode or not result.stdout:
        raise ValueError(ERROR)
    return result.stdout


def read(kind, field, ref):
    if not isinstance(ref, str) or not ID.fullmatch(ref):
        raise ValueError(ERROR)
    try:
        path = directory() / ref
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError(ERROR)
        return json.loads(_run("decrypt", path.read_bytes(), kind, field, ref))
    except (OSError, ValueError):
        raise ValueError(ERROR) from None


def write(kind, field, value):
    ref = "svc-" + secrets.token_hex(16) + ".cred"
    encrypted = _run("encrypt", json.dumps(value).encode(), kind, field, ref)
    try:
        path = directory() / ref
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if read(kind, field, ref) != value:
            raise ValueError(ERROR)
    except OSError:
        raise ValueError(ERROR) from None
    return ref


def prune(keep):
    # Caller holds an IMMEDIATE transaction. Rolled back writes can leave only ciphertext.
    for path in directory().glob("svc-*.cred"):
        if ID.fullmatch(path.name) and path.name not in keep:
            path.unlink(missing_ok=True)
