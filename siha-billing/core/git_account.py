"""GitHub transport for owner operations. Git never receives a secret argument."""
import base64
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa, ec

GIT = "/usr/bin/git"
HOST_KEY = b"github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n"
FIELDS = {
    "repository": ("URL репозитория", "text"),
    "branch": ("Рабочая ветка", "text"),
    "author": ("Имя автора · user.name", "text"),
    "email": ("Email автора · user.email", "email"),
    "method": ("Авторизация", "select"),
    "secret": ("Секрет", "password"),
}
FAILURE = "Не удалось подключиться. Проверьте репозиторий, доступ и способ авторизации."


def profile(values, previous=None, *, probe=False):
    from core import services
    if not isinstance(values, dict) or set(values) - FIELDS.keys():
        raise ValueError("Проверьте поля Git.")
    data = {}
    for key, (label, _) in FIELDS.items():
        raw = values.get(key, "")
        if probe and key in ("author", "email") and not raw:
            # ls-remote does not create a commit or use an author identity.
            raw = "Git" if key == "author" else "probe@example.invalid"
        if not isinstance(raw, str) or len(raw) > (32768 if key == "secret" else 254):
            raise ValueError("Проверьте поле «" + label + "».")
        data[key] = raw.strip()
        if key == "branch" and not data[key]:
            continue
        if key != "secret" and (not data[key] or not raw.isprintable()):
            raise ValueError("Заполните поле «" + label + "».")
    # Only the trusted host. No embedded credentials, query, local paths or remote helpers.
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                         r"([a-zA-Z0-9][a-zA-Z0-9-]{0,38})/([a-zA-Z0-9_.-]{1,104})/?", data["repository"])
    if not match or match[2].removesuffix(".git") in ("", ".", ".."):
        raise ValueError("Укажите github.com/владелец/репозиторий в формате HTTPS или SSH без токена.")
    data["repository"] = f"https://github.com/{match[1]}/{match[2].removesuffix('.git')}.git"
    branch = data["branch"]
    if branch and (branch.startswith(("-", "refs/")) or branch == "HEAD"
            or subprocess.run([GIT, "check-ref-format", "refs/heads/" + branch], cwd="/",
                              capture_output=True, timeout=3).returncode):
        raise ValueError("Укажите имя ветки без refs/heads/.")
    services.email(data["email"])
    if any(c in data["author"] for c in "<>"):
        raise ValueError("Имя автора не должно содержать угловых скобок.")
    if data["method"] not in ("pat", "ssh"):
        raise ValueError("Выберите PAT или SSH.")
    if not data["secret"] and previous and previous["method"] == data["method"]:
        data["secret"] = previous.get("secret", "")
    if not data["secret"]:
        if probe and data["method"] == "pat" and not previous:
            return data  # explicitly labelled public, read-only probe
        raise ValueError("При добавлении или смене авторизации нужен новый секрет.")
    if data["method"] == "pat":
        if not re.fullmatch(r"[a-zA-Z0-9_]{20,255}", data["secret"]):
            raise ValueError("Проверьте формат Personal Access Token.")
    else:
        key = (data["secret"].replace("\r\n", "\n") + "\n").encode()
        try:
            load = (serialization.load_ssh_private_key if key.startswith(b"-----BEGIN OPENSSH")
                    else serialization.load_pem_private_key)
            obj = load(key, password=None)
            if not isinstance(obj, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey, ec.EllipticCurvePrivateKey)):
                raise ValueError
            # Normalize PEM and drop comments or trailing data before passing to OpenSSH.
            data["secret"] = obj.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                                serialization.NoEncryption()).decode()
        except Exception:
            raise ValueError("Укажите закрытый ключ OpenSSH или PEM без парольной фразы.") from None
    return data


def environment():
    # Do not forward the service environment, tracing options, agent or credential caches.
    return dict(PATH="/usr/bin:/bin", HOME="/nonexistent", LC_ALL="C", GIT_TERMINAL_PROMPT="0",
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ALLOW_PROTOCOL="https:ssh")


def _memory(file, content):
    os.fchmod(file.fileno(), 0o600)
    file.write(content)
    file.flush()
    return f"/proc/{os.getpid()}/fd/{file.fileno()}"


def active_branch(root=None):
    """Resolve on every operation. A detached HEAD must never become a branch name."""
    repo = Path(root or os.environ.get("APPAZ_REPO_DIR") or Path(__file__).resolve().parents[2]).resolve()
    try:
        result = subprocess.run([GIT, "-c", "safe.directory=" + str(repo),
                                 "rev-parse", "--abbrev-ref", "HEAD"],
                                env=environment(), cwd=repo, capture_output=True, timeout=5)
        name = result.stdout.decode().strip()
        if not result.returncode and name and name != "HEAD" and name.isprintable():
            return name
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    raise ValueError("Рабочая ветка не определена. Проверьте репозиторий и состояние HEAD.")


def execute(data, operation, root=None, *, dry_run=False, route=None):
    from core import service_routes
    if (route or service_routes.route("git"))=="master_proxy":
        from core import proxy_transport
        import asyncio
        def run(port):
            return _execute(data,operation,root,dry_run=dry_run,port=port)
        try:
            return asyncio.run(proxy_transport.git(run,data["method"]=="ssh"))
        except Exception:
            raise ValueError("GitHub недоступен через прокси мастера. Проверьте пул и профиль.") from None
    return _execute(data,operation,root,dry_run=dry_run)


def _execute(data, operation, root=None, *, dry_run=False,port=None):
    """Use only the configured destination. Never persist credentials, identity or remote."""
    env = environment()
    url = data["repository"]
    branch = data.get("branch") or active_branch(root)
    ref = "refs/heads/" + branch
    args = [GIT, "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
            "-c", "http.followRedirects=false", "-c", "http.sslVerify=true",
            "-c", "user.name=" + data["author"], "-c", "user.email=" + data["email"]]
    if operation != "ls-remote":
        args += ["-c", "safe.directory=" + str(root)]
        current = subprocess.run(args + ["symbolic-ref", "-q", "HEAD"], cwd=root, env=env,
                                 capture_output=True, timeout=5)
        if current.returncode or current.stdout.decode().strip() != ref:
            raise ValueError("Рабочая ветка сервера отличается от ветки в профиле Git.")
    with tempfile.TemporaryFile(dir="/dev/shm") as secret, tempfile.TemporaryFile(dir="/dev/shm") as hosts:
        if data["method"] == "ssh":
            url = "git@github.com:" + url.removeprefix("https://github.com/")
            env["GIT_SSH_VARIANT"] = "ssh"
            env["GIT_SSH_COMMAND"] = shlex.join([
                "/usr/bin/ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                "-o", "IdentityAgent=none", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
                "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no",
                "-o", "UserKnownHostsFile=" + _memory(hosts, HOST_KEY),
                "-i", _memory(secret, data["secret"].encode())])
        elif data["secret"]:
            # Force Basic on the first request, even when the repo supports anonymous reads.
            auth = base64.b64encode(("x-access-token:" + data["secret"]).encode())
            header = b'[http "' + url.encode() + b'"]\n\textraHeader = Authorization: Basic ' + auth + b'\n'
            args += ["-c", "include.path=" + _memory(secret, header)]
        if port:
            if data["method"]=="ssh":
                env["GIT_SSH_COMMAND"] += f" -o Hostname=127.0.0.1 -o HostKeyAlias=github.com -p {port}"
            else:
                args += ["-c",f"http.proxy=http://127.0.0.1:{port}"]
        if operation == "ls-remote":
            args += ["ls-remote", "--exit-code", "--refs", url, ref]
        elif operation == "pull":
            args += ["pull", "--ff-only", "--no-rebase", "--no-recurse-submodules", url, ref]
        elif operation == "push":
            args += ["push", "--no-recurse-submodules"] + (["--dry-run"] if dry_run else []) + [url, "HEAD:" + ref]
        else:
            raise ValueError("Неизвестная операция Git.")
        try:
            result = subprocess.run(args, cwd=root or "/", env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=18 if operation == "ls-remote" else 95)
        except subprocess.TimeoutExpired:
            raise ValueError("Git не ответил вовремя.") from None
        if result.returncode == 2 and operation == "ls-remote":
            raise ValueError("Репозиторий доступен, но ветка не найдена.")
        if result.returncode:
            raise ValueError(FAILURE if operation == "ls-remote" else
                             "Git не выполнил операцию. Проверьте доступ, ветку и локальные изменения.")
    return branch


def activate():
    """Only the admin process and its children use the wrapper, including publish.sh."""
    if not os.environ.get("IMPERIA_OWNER_DIR"):
        return
    directory = Path(__file__).resolve().parents[1] / "scripts" / "admin-git"
    if not os.access(directory / "git", os.X_OK):
        raise RuntimeError("Нет исполняемого обработчика scripts/admin-git/git")
    os.environ["IMPERIA_GIT_PYTHON"] = sys.executable
    os.environ["PATH"] = str(directory) + os.pathsep + os.environ["PATH"]


def main(argv):
    from core import owner, services
    root = Path.cwd()
    pos = 0
    while argv[pos:pos+1] == ["-C"]:
        root = root / argv[pos + 1]
        pos += 2
    op = argv[pos] if pos < len(argv) else ""
    if op not in ("pull", "push", "commit"):
        os.execv(GIT, [GIT, *argv])
    with owner.db() as conn:
        row = conn.execute("SELECT kind, data FROM integrations WHERE kind='git' AND enabled=1").fetchone()
    if not row:
        os.execv(GIT, [GIT, *argv])
    data = services.decode(row)
    if not data.get("branch"):
        data["branch"] = active_branch(root)
    if op == "commit":
        if active_branch(root) != data["branch"]:
            raise ValueError("Рабочая ветка сервера отличается от ветки в профиле Git.")
        os.execv(GIT, [GIT, "-c", "user.name=" + data["author"], "-c", "user.email=" + data["email"], *argv])
    opts = argv[pos+1:]
    allowed = {"--ff-only"} if op == "pull" else {"--dry-run"}
    operands = [arg for arg in opts if arg not in allowed]
    if operands not in ([], ["origin"], ["origin", data["branch"]], ["origin", "HEAD"]):
        raise ValueError("Используйте ветку и репозиторий активного профиля Git.")
    execute(data, op, root.resolve(), dry_run="--dry-run" in opts)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        main(sys.argv[1:])
    except Exception as exc:
        print(str(exc) if type(exc) is ValueError and str(exc).startswith(("Git ", "Используйте ", "Рабочая "))
              else "Ошибка интеграции Git. Проверьте настройки.", file=sys.stderr)
        sys.exit(1)
