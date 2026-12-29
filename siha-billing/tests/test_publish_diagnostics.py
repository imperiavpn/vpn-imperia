"""Offline diagnostics. No real accounts, no publication and no external network."""
import asyncio
import json
import os
from pathlib import Path
import pty
import secrets
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.admin import node_tokens as api
from core import git_account as git


@pytest.mark.parametrize("reason,code", [
    ("error: Your local changes to the following files would be overwritten by merge:", "local_changes"),
    ("error: The following untracked working tree files would be overwritten by merge:", "local_changes"),
    ("fatal: Not possible to fast-forward, aborting.", "conflict"),
    ("fatal: You have not concluded your merge (MERGE_HEAD exists)", "conflict"),
    ("error: insufficient permission to add an object to repository database", "permissions"),
    ("fatal: Unable to create '.git/index.lock': Permission denied", "permissions"),
    ("fatal: detected dubious ownership in repository", "permissions"),
    ("fatal: cannot open '.git/FETCH_HEAD': Read-only file system", "permissions"),
    ("fatal: Unable to create '.git/index.lock': File exists", "locked"),
    ("git@github.com: Permission denied (publickey).", "auth"),
    ("fatal: Authentication failed for", "auth"),
    ("fatal: The requested URL returned error: 403", "auth"),
    ("fatal: couldn't find remote ref refs/heads/other", "branch"),
    ("fatal: no tracking information", "branch"),
    ("fatal: Could not resolve host: github.com", "network"),
    ("fatal: Failed to connect to github.com", "network"),
    ("fatal: Failed to connect: Connection timed out", "timeout"),
    ("Host key verification failed.", "tls"),
    ("remote: Repository not found.", "repository"),
    ("fatal: unexpected detail", "unknown"),
])
def test_failure_never_echoes_remote_content(reason, code, caplog):
    token = secrets.token_hex(16)
    password = secrets.token_urlsafe(27)
    raw = (f"\x1b[31m{reason}\x1b[0m\nhttps://admin:{password}@example.invalid/{token}\n"
           f"Authorization: Basic {password}\nprivate_key={password}\n"
           f"-----BEGIN OPENSSH PRIVATE KEY-----\n{password}\n-----END OPENSSH PRIVATE KEY-----")
    branch = "refs/heads/base-f2f932e"
    responses = [subprocess.CompletedProcess([], 0, branch.encode(), b""),
                 subprocess.CompletedProcess([], 1, None, raw.encode())]
    profile = dict(repository="https://github.com/example/example.git", method="pat",
                   author="QA",email="qa@example.invalid",branch="base-f2f932e",secret=password)
    with patch.object(subprocess, "run", side_effect=responses) as run:
        with pytest.raises(git.GitFailure) as failure:
            git.execute(profile, "pull", Path("/"), route="direct")
        assert run.call_args.kwargs["stderr"] == subprocess.PIPE
    assert failure.value.code == code
    result = api._publish_result(token, True, 1, ("\x1b[0;32m[publish]\x1b[0m\n"+str(failure.value)).encode())
    assert result["code"] == "git_"+code and not result["ok"]
    for raw_result in (result,api._publish_result(token,True,1,raw.encode()),
                       api._publish_result(token,True,0,raw.encode())):
        public = json.dumps(raw_result, ensure_ascii=False)+caplog.text+str(failure.value)
        assert all(item not in public for item in (token,password,"Authorization","PRIVATE KEY",
                                                    "example.invalid","[0;32m","\\u001b","\x1b"))


def test_git_timeout_has_no_private_details():
    with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("sensitive", 1)):
        with pytest.raises(git.GitFailure) as failure:
            git.execute(dict(repository="https://github.com/example/example.git", method="pat",
                             branch="test", author="QA",email="qa@example.invalid",secret=""),
                        "ls-remote",route="direct")
    assert failure.value.code=="timeout" and "sensitive" not in str(failure.value)


@pytest.mark.parametrize("tty,no_color", [(False,False),(False,True),(True,True),(True,False)])
def test_publish_color(tmp_path, tty, no_color):
    script = Path(__file__).resolve().parents[2]/"appaz-vpn/deploy/master/publish.sh"
    env = dict(PATH="/usr/bin:/bin", REPO_DIR=str(tmp_path), PUBLISH_DIR=str(tmp_path),
               BASE_URL="https://test.invalid/test", PULL="0")
    if no_color:
        env["NO_COLOR"] = "1"
    if tty:
        master,slave=pty.openpty()
        try:
            proc=subprocess.run(["bash",script],env=env,stdout=slave,stderr=slave,timeout=4)
            output=os.read(master,4096)
        finally:
            os.close(slave)
            os.close(master)
    else:
        proc=subprocess.run(["bash",script],env=env,capture_output=True,timeout=4)
        output=proc.stderr
    assert proc.returncode==1 and b"[publish]" in output
    assert (b"\x1b[" in output)==(tty and not no_color)
    assert "\x1b" not in git.strip_ansi(output.decode())


@pytest.mark.asyncio
async def test_failure_isolation_and_audit(monkeypatch,caplog):
    from contextlib import asynccontextmanager
    tokens = [secrets.token_hex(16) for _ in range(2)]
    @asynccontextmanager
    async def acquire():
        yield object()
    request=SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),
        app=SimpleNamespace(state=SimpleNamespace(db=SimpleNamespace(acquire=acquire))),
        json=AsyncMock(return_value={"pull":True}))
    monkeypatch.setattr(api, "_scan_fs_tokens", lambda base: tokens)
    from stores import project_settings
    monkeypatch.setattr(project_settings,"publish_base",AsyncMock(return_value="https://test.invalid/appaz-deploy"))
    monkeypatch.setattr(api.nt, "list_db", AsyncMock(return_value=[]))
    monkeypatch.setattr(api.nt, "publish_script", lambda repo: __file__)
    monkeypatch.setattr(api.nt, "publish_env", lambda *a,**kw: {"PULL":"1"})
    monkeypatch.setattr(api.audit_log, "admin_who", lambda r:"qa")
    write = AsyncMock()
    monkeypatch.setattr(api.audit_log,"log_action",write)
    success=SimpleNamespace(returncode=0,communicate=AsyncMock(return_value=(b"ok",None)))
    spawn=AsyncMock(side_effect=[PermissionError(tokens[0]),success])
    monkeypatch.setattr(asyncio, "create_subprocess_exec",spawn)
    data = await api.api_node_token_publish(request)
    assert [r["ok"] for r in data["results"]]==[False,True]
    assert write.await_args.kwargs["details"]["failures"][0]["code"]=="publish_permissions"
    assert all(t not in str(data)+caplog.text+str(write.await_args) for t in tokens)
    assert all(call.kwargs["env"]["NO_COLOR"]=="1" for call in spawn.await_args_list)
