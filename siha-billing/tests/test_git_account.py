"""Run with the isolated owner test DB. No remote writes or real accounts."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from core import git_account as git, owner, services


@unittest.skipUnless(os.environ.get("DB_NAME") == "imperia_owner_test", "isolated owner tests only")
class GitTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.enterContext(patch.dict(os.environ, IMPERIA_OWNER_DIR=work.name))
        services.cipher()  # Load config before opening a write transaction.
        owner.initialize()
        self.info = dict(repository="https://github.com/imperiavpn/vpn-imperia.git",
                         branch="base-f2f932e", author="QA", email="qa@example.invalid",
                         method="pat", secret=secrets.token_hex(30))

    def test_storage_and_validation(self):
        with owner.db(True) as c:
            services.update(c, "git", "save", self.info)
            row = c.execute("SELECT * FROM integrations").fetchone()
            self.assertFalse(row["enabled"])
            self.assertNotIn(self.info["secret"].encode(), row["data"])
            self.assertNotIn("secret", services.public(c)[0]["values"])
            services.update(c, "git", "save", dict(self.info, author="Edit", secret=""))
            profile = services.decode(c.execute("SELECT * FROM integrations").fetchone())
            self.assertTrue(profile["secret"] == self.info["secret"])
            self.assertEqual(profile["author"], "Edit")
            for changes in (dict(repository="https://example.invalid/a/b"), dict(repository="file:///tmp"),
                            dict(repository="https://user:token@github.com/user/repo"),
                            dict(repository="https://github.com/u/r.git?secret"), dict(branch="-u"),
                            dict(branch="test..other"), dict(author="Name\nInjected"), dict(secret="bad"),
                            dict(method="ssh", secret=""), dict(method="ssh", secret="not a key")):
                with self.assertRaises(ValueError):
                    services.update(c, "git", "save", dict(self.info, **changes))
            services.update(c, "git", "delete", {})
            self.assertEqual(services.public(c), [])

    def test_pat_transport(self):
        expected = b"Basic " + base64.b64encode(("x-access-token:" + self.info["secret"]).encode())
        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("Authorization", "").encode() != expected:
                    self.send_error(401)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"a"*40 + b"\trefs/heads/base-f2f932e\n")

        with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            data = dict(self.info, repository=f"http://127.0.0.1:{server.server_port}/qa.git")
            try:
                with patch.object(git, "environment", return_value=dict(git.environment(), GIT_ALLOW_PROTOCOL="http")):
                    git.execute(data, "ls-remote")
                    with self.assertRaisesRegex(ValueError, "ветка не найдена"):
                        git.execute(dict(data, branch="missing"), "ls-remote")
                    with self.assertRaisesRegex(ValueError, "Не удалось"):
                        git.execute(dict(data, secret=secrets.token_hex(30)), "ls-remote")
            finally:
                server.shutdown()
                thread.join()

    def test_ssh_transport(self):
        key = ed25519.Ed25519PrivateKey.generate()
        raw = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
        data = git.profile(dict(self.info, repository="git@github.com:imperiavpn/vpn-imperia.git",
                                method="ssh", secret=raw))
        with owner.db(True) as c:
            services.update(c, "git", "save", data)
            self.assertNotIn("secret", services.public(c)[0]["values"])
            self.assertNotIn(b"PRIVATE KEY", c.execute("SELECT data FROM integrations").fetchone()[0])
        run = subprocess.run
        files = []
        def check(argv, **kwargs):
            self.assertNotIn("PRIVATE KEY", str((argv, kwargs)))
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            args = shlex.split(kwargs["env"]["GIT_SSH_COMMAND"])
            self.assertIn("StrictHostKeyChecking=yes", args)
            path = Path(args[args.index("-i") + 1])
            files.append(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            public = run(["ssh-keygen", "-y", "-f", path], capture_output=True, check=True).stdout
            self.assertTrue(public.startswith(key.public_key().public_bytes(
                serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)))
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(subprocess, "run", side_effect=check):
            git.execute(data, "ls-remote")
        self.assertFalse(files[0].exists())

    def test_admin_commands(self):
        with owner.db(True) as c:
            services.update(c, "git", "save", self.info)
            services.update(c, "git", "enable", {})
        git.activate()
        work = Path(os.environ["IMPERIA_OWNER_DIR"]) / "work"
        subprocess.run([git.GIT, "init", "-q", "-b", "other", work], check=True)
        before = (work / ".git/config").read_bytes()
        # Real PATH and the flags used in publish.sh. Branch mismatch must stop before any network.
        result = subprocess.run(["git", "-C", work, "pull", "--ff-only"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Рабочая ветка", result.stderr.decode())
        self.assertNotIn(self.info["secret"].encode(), result.stderr)
        self.assertEqual((work / ".git/config").read_bytes(), before)
        with patch.object(git, "execute") as execute:
            git.main(["-C", str(work), "pull", "--ff-only"])
            self.assertEqual(execute.call_args.args[1], "pull")
            git.main(["-C", str(work), "push", "--dry-run", "origin", self.info["branch"]])
            self.assertEqual(execute.call_args.args[1], "push")
            self.assertTrue(execute.call_args.kwargs["dry_run"])
            with self.assertRaises(ValueError):
                git.main(["push", "origin", "other"])
        with (patch.object(os, "execv", side_effect=SystemExit) as run, self.assertRaises(SystemExit),
              patch.object(git, "active_branch", return_value=self.info["branch"])):
            git.main(["commit", "-m", "QA"])
        self.assertIn("user.name=QA", run.call_args.args[1])
        self.assertIn("user.email=qa@example.invalid", run.call_args.args[1])
        with owner.db(True) as c:
            services.update(c, "git", "disable", {})
        with patch.object(os, "execv", side_effect=SystemExit) as run, self.assertRaises(SystemExit):
            git.main(["pull", "--ff-only"])
        run.assert_called_once_with(git.GIT, [git.GIT, "pull", "--ff-only"])

    def test_auto_branch(self):
        for value in ("", "  "):
            self.assertEqual(git.profile(dict(self.info, branch=value))["branch"], "")
        data = self.info.copy()
        del data["branch"]
        self.assertEqual(git.profile(data)["branch"], "")
        with owner.db(True) as c:
            services.update(c, "git", "save", data)
            services.update(c, "git", "enable", {})
        with patch.object(git, "execute") as execute, patch.object(git, "active_branch",
                                                                  side_effect=["feature/a", "feature/b"]):
            git.main(["pull", "--ff-only"])
            self.assertEqual(execute.call_args.args[0]["branch"], "feature/a")
            git.main(["push", "--dry-run"])
            self.assertEqual(execute.call_args.args[0]["branch"], "feature/b")
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"HEAD\n")):
            with self.assertRaises(ValueError):
                git.active_branch()

    def test_migration_rotation_and_clear(self):
        import json
        from core import service_creds
        old = services.cipher().encrypt(json.dumps(self.info).encode())
        with owner.db(True) as c:
            c.execute("INSERT INTO integrations VALUES('git',1,?)", (old,))
        with patch.object(service_creds, "write", side_effect=ValueError("test")), self.assertRaises(ValueError):
            services.migrate()
        with owner.db() as c:
            self.assertTrue(c.execute("SELECT data FROM integrations").fetchone()[0] == old)
        services.migrate()
        services.migrate()
        with owner.db(True) as c:
            row = c.execute("SELECT * FROM integrations").fetchone()
            self.assertTrue(services.decode(row) == self.info)
            self.assertTrue(row["enabled"])
            self.assertNotIn(self.info["secret"].encode(), row["data"])
            first = service_creds.directory() / services.metadata(row)["credentials"]["secret"]
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.info["secret"].encode(), first.read_bytes())
            with patch.object(service_creds, "read", side_effect=AssertionError):
                view = services.public(c)[0]
                self.assertEqual(view["secrets"], {"secret": True})
                self.assertNotIn("secret", view["values"])
            services.update(c, "git", "save", dict(self.info, secret=secrets.token_hex(30)))
        services.prune()
        self.assertFalse(first.exists())
        with owner.db(True) as c:
            services.update(c, "git", "clear", {"field": "secret"})
            view = services.public(c)[0]
            self.assertFalse(view["enabled"])
            self.assertFalse(view["secrets"]["secret"])
            with self.assertRaises(ValueError):
                services.update(c, "git", "enable", {})
        services.prune()
        self.assertFalse(list(service_creds.directory().iterdir()))
