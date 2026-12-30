#!/usr/bin/python3 -I
"""Install root:root 0700 as /usr/local/sbin/imperia-admin-entry on the test master."""
import argparse
import datetime
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ACL = Path("/etc/nginx/snippets/imperia-admin-allow.conf")
SNIPPET = ACL.with_name("imperia-base-admin.conf")
PREVIOUS = Path("/root/imperia-base/admin-allow.previous")
OWNER = "/srv/imperia-base/repo/siha-billing/core/owner.py"
URL = "https://test.klac.website/admin"


def address(override=None):
    ssh = (os.environ.get("SSH_CLIENT") or os.environ.get("SSH_CONNECTION") or "").split()
    if not ssh:
        raise ValueError("Нужен вход по SSH.")
    ip = ipaddress.IPv4Address(override if override is not None else ssh[0])
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ValueError("Нужен публичный IPv4.")
    return str(ip)


def replace(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as t:
        temp = Path(t.name)
        try:
            t.write(data)
            t.flush()
            os.fsync(t.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def reload_nginx():
    subprocess.run(["/usr/sbin/nginx", "-t", "-q"], check=True, timeout=10)
    subprocess.run(["/usr/bin/systemctl", "reload", "nginx"], check=True, timeout=20)


def issue(ip):
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", "imperiabase", "--", "/usr/bin/env", "-i",
         "IMPERIA_OWNER_DIR=/var/lib/imperia-owner", "/srv/imperia-base/venv/bin/python",
         "-I", "-B", OWNER, "--entry", ip],
        cwd="/", capture_output=True, timeout=10, check=True,
    )
    entry = json.loads(result.stdout)
    if (entry["ip"] != ip or not re.fullmatch(r"IM-[A-Za-z0-9_-]{43}", entry["code"])
            or not time.time() < entry["expires"] <= time.time() + 300):
        raise RuntimeError("Invalid owner response")
    return {"ip": ip, "code": entry["code"], "expires": entry["expires"], "url": URL}


def update(ip):
    if (ACL.is_symlink() or ACL.stat().st_uid != os.geteuid() or ACL.stat().st_mode & 0o077
            or f"include {ACL};" not in SNIPPET.read_text().splitlines()):
        raise RuntimeError("Unexpected nginx configuration")
    old = ACL.read_bytes()
    proposed = f"allow 127.0.0.1/32;\nallow {ip}/32;\ndeny all;\n".encode("ascii")
    replace(PREVIOUS, old)
    try:
        if proposed != old:
            replace(ACL, proposed)
        reload_nginx()
        return issue(ip)
    except BaseException:
        if proposed != old:
            replace(ACL, old)
            try:
                reload_nginx()
            except Exception:
                print("Проверьте nginx после восстановления файла.", file=sys.stderr)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("ipv4", nargs="?")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit("Требуется root через SSH.")
    try:
        ip = address(args.ipv4)
    except ValueError:
        sys.exit("Требуется SSH и один публичный IPv4 без маски.")
    os.umask(0o077)
    try:
        with open("/run/imperia-admin-entry.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            entry = update(ip)
    except BlockingIOError:
        sys.exit("Уже выполняется замена адреса. Повторите через несколько секунд.")
    except Exception as exc:
        sys.exit(f"Вход не подготовлен ({type(exc).__name__}). Проверьте nginx и службу владельца.")
    if args.json:
        print(json.dumps(entry))
    else:
        end = datetime.datetime.fromtimestamp(entry["expires"], datetime.timezone.utc)
        print(f"Разрешён {ip}/32. Старые клиентские IP и подсети удалены.")
        print("Одноразовый код:", entry["code"])
        print(f"Действует 5 минут, до {end:%H:%M:%S} UTC.")
        print(URL)


if __name__ == "__main__":
    main()
