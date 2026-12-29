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


# Only these messages can cross the process boundary. Git can echo credentials,
# arbitrary paths, command arguments and remote-controlled text on stderr.
MESSAGES = {
    "local_changes": "Локальные изменения или новые файлы мешают обновлению. Сверьте рабочую копию с веткой.",
    "conflict": "История разошлась или есть незавершённое слияние. Проверьте состояние репозитория.",
    "permissions": "Недостаточно прав на файлы репозитория. Проверьте владельца и доступ службы.",
    "locked": "Репозиторий занят. Дождитесь завершения другой операции Git.",
    "auth": "Не удалось авторизоваться на GitHub. Проверьте доступ профиля к репозиторию.",
    "repository": "Репозиторий не найден или недоступен. Проверьте URL и права профиля.",
    "network": "Нет связи с GitHub. Проверьте DNS, сеть и выбранный маршрут.",
    "tls": "Не удалось проверить сертификат или ключ хоста GitHub. Проверьте доверие к серверу.",
    "branch": "Рабочая ветка не найдена или отличается от ветки профиля. Проверьте HEAD и профиль Git.",
    "timeout": "Истекло время ожидания ответа Git. Перед повтором проверьте состояние репозитория.",
    "profile": "Не удалось загрузить активный профиль Git. Проверьте настройки и доступ к кредам.",
    "unknown": "Не удалось выполнить операцию. Проверьте состояние репозитория и интеграцию Git.",
}


class GitFailure(ValueError):
    def __init__(self, code):
        self.code = code if code in MESSAGES else "unknown"
        super().__init__(f"Git [{self.code}] {MESSAGES[self.code]}")


_ANSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def strip_ansi(text):
    return _ANSI.sub("", text)


def classify(stderr):
    """Match diagnostics in LC_ALL=C. Never return the input, even for unknown failures."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    text = strip_ansi(stderr or "").lower()
    for code, patterns in (
        ("local_changes", ("your local changes", "would be overwritten", "untracked working tree files",
                           "unstaged changes", "index contains uncommitted changes", "would be lost by merge")),
        ("conflict", ("not possible to fast-forward", "non-fast-forward", "unmerged files", "not concluded your merge",
                      "divergent branches", "unrelated histories", "conflict (", "merge_head exists")),
        ("branch", ("couldn't find remote ref", "remote branch ", "not a valid ref", "no tracking information",
                    "not currently on a branch", "does not match any", "no such ref was fetched")),
        ("timeout", ("timed out", "timeout", "operation too slow")),
        ("tls", ("host key verification failed", "remote host identification has changed",
                 "certificate verification failed", "ssl certificate problem", "server certificate verification")),
        ("auth", ("permission denied (publickey", "authentication failed", "invalid username",
                  "could not read username", "could not read password", "access denied",
                  "write access to repository", "returned error: 401", "returned error: 403",
                  "remote: permission to ", "authentication required")),
        ("repository", ("repository not found", "not a git repository", "returned error: 404",
                        "does not appear to be a git repository")),
        ("permissions", ("permission denied", "operation not permitted", "read-only file system",
                         "dubious ownership", "insufficient permission", "unsafe repository")),
        ("locked", ("another git process", "index.lock", "cannot lock ref", ".lock': file exists")),
        ("network", ("could not resolve", "couldn't resolve", "failed to connect", "couldn't connect",
                     "connection refused", "connection reset", "network is unreachable", "no route to host",
                     "temporary failure in name resolution", "proxy connect", "connection closed",
                     "returned error: 502", "returned error: 503", "returned error: 504")),
    ):
        if any(pattern in text for pattern in patterns):
            return code
    return "unknown"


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
        if result.returncode:
            raise GitFailure(classify(result.stderr))
    except subprocess.TimeoutExpired:
        raise GitFailure("timeout") from None
    except PermissionError:
        raise GitFailure("permissions") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise GitFailure("repository") from None
    raise GitFailure("branch")


def execute(data, operation, root=None, *, dry_run=False, route=None):
    from core import service_routes
    if (route or service_routes.route("git"))=="master_proxy":
        from core import proxy_transport
        import asyncio
        def run(port):
            return _execute(data,operation,root,dry_run=dry_run,port=port)
        try:
            return asyncio.run(proxy_transport.git(run,data["method"]=="ssh"))
        except GitFailure:
            raise
        except TimeoutError:
            raise GitFailure("timeout") from None
        except Exception:
            raise GitFailure("network") from None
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
        try:
            current = subprocess.run(args + ["symbolic-ref", "-q", "HEAD"], cwd=root, env=env,
                                     capture_output=True, timeout=5)
        except subprocess.TimeoutExpired:
            raise GitFailure("timeout") from None
        except PermissionError:
            raise GitFailure("permissions") from None
        except OSError:
            raise GitFailure("repository") from None
        if current.returncode or current.stdout.strip() != ref.encode():
            raise GitFailure(classify(current.stderr) if current.stderr else "branch")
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
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    timeout=18 if operation == "ls-remote" else 95)
        except subprocess.TimeoutExpired:
            raise GitFailure("timeout") from None
        except PermissionError:
            raise GitFailure("permissions") from None
        except OSError:
            raise GitFailure("repository") from None
        if result.returncode == 2 and operation == "ls-remote":
            raise GitFailure("branch")
        if result.returncode:
            raise GitFailure(classify(result.stderr))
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
            raise GitFailure("branch")
        os.execv(GIT, [GIT, "-c", "user.name=" + data["author"], "-c", "user.email=" + data["email"], *argv])
    opts = argv[pos+1:]
    allowed = {"--ff-only"} if op == "pull" else {"--dry-run"}
    operands = [arg for arg in opts if arg not in allowed]
    if operands not in ([], ["origin"], ["origin", data["branch"]], ["origin", "HEAD"]):
        raise GitFailure("branch")
    execute(data, op, root.resolve(), dry_run="--dry-run" in opts)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        main(sys.argv[1:])
    except GitFailure as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print(str(GitFailure("profile")), file=sys.stderr)
        sys.exit(1)
