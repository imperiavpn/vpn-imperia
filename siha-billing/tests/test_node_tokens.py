"""Чистые функции токенов заведения нод (2.2). Тест=бой; БД/FS не нужны."""
from __future__ import annotations

import pytest

from stores import node_tokens as nt


def test_valid_token():
    assert nt.valid_token("244e7948321370f2f9fa317e")      # 24 hex (реальный)
    assert nt.valid_token("2a1b3ea928067c54fabbb4f3")
    assert nt.valid_token("ABCDEF0123456789")              # нормализуется в lower
    assert not nt.valid_token("short")
    assert not nt.valid_token("zz1b3ea928067c54fabbb4f3")  # не hex
    assert not nt.valid_token("")
    assert not nt.valid_token("../etc/passwd")             # анти-инъекция
    assert not nt.valid_token("a" * 65)                    # слишком длинный


def test_publish_paths():
    assert nt.publish_dir("/var/www/appaz-deploy/", "abc123def456aaaa") == "/var/www/appaz-deploy/abc123def456aaaa"
    assert nt.publish_url("https://sihavpn.site/appaz-deploy", "abc123def456aaaa") == "https://sihavpn.site/appaz-deploy/abc123def456aaaa"
    assert nt.publish_script("/opt/vpn_billing/appaz-deploy/") == "/opt/vpn_billing/appaz-deploy/appaz-vpn/deploy/master/publish.sh"


def test_publish_env_enroll_on_off():
    env = nt.publish_env("244e7948321370f2f9fa317e",
                         repo_dir="/opt/vpn_billing/appaz-deploy",
                         dir_base="/var/www/appaz-deploy",
                         url_base="https://sihavpn.site/appaz-deploy",
                         enroll_ssh=True)
    assert env["REPO_DIR"] == "/opt/vpn_billing/appaz-deploy"
    assert env["PULL"] == "0"
    assert env["PUBLISH_DIR"] == "/var/www/appaz-deploy/244e7948321370f2f9fa317e"
    assert env["BASE_URL"] == "https://sihavpn.site/appaz-deploy/244e7948321370f2f9fa317e"
    assert env["PUBLISH_PUBKEY"] == "1"
    # enroll off → PUBLISH_PUBKEY=0; pull on → PULL=1
    env2 = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                          url_base="https://h/x", enroll_ssh=False, pull=True)
    assert env2["PUBLISH_PUBKEY"] == "0"
    assert env2["PULL"] == "1"


def test_publish_env_rejects_bad_token():
    with pytest.raises(ValueError):
        nt.publish_env("../evil", repo_dir="/r", dir_base="/d",
                       url_base="https://h", enroll_ssh=True)


def test_publish_env_master_api_host():
    # пусто → MASTER_API_HOST="" (нода возьмёт host из BASE_URL)
    env = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                         url_base="https://sihavpn.site/appaz-deploy", enroll_ssh=True)
    assert env["MASTER_API_HOST"] == ""
    # задан (EDGE_MASTER_ADDR) — чистим от схемы/слэша → голый host
    env2 = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                          url_base="https://sihavpn.site/appaz-deploy", enroll_ssh=True,
                          master_api_host="https://stability.sihavpn.site/")
    assert env2["MASTER_API_HOST"] == "stability.sihavpn.site"
    # голый host — как есть
    env3 = nt.publish_env("244e7948321370f2f9fa317e", repo_dir="/r", dir_base="/d",
                          url_base="https://h/x", enroll_ssh=True,
                          master_api_host="stability.sihavpn.site")
    assert env3["MASTER_API_HOST"] == "stability.sihavpn.site"


def test_merge_tokens():
    fs = ["244e7948321370f2f9fa317e", "2a1b3ea928067c54fabbb4f3", "nothex", "AAAA1111BBBB2222"]
    db = [{"token": "244e7948321370f2f9fa317e", "label": "Финляндия", "enroll_ssh": False}]
    out = nt.merge_tokens(fs, db)
    toks = {d["token"] for d in out}
    # невалидный 'nothex' выкинут; остальные есть
    assert "nothex" not in toks
    assert "244e7948321370f2f9fa317e" in toks
    assert "aaaa1111bbbb2222" in toks           # нормализован в lower
    d0 = next(d for d in out if d["token"] == "244e7948321370f2f9fa317e")
    assert d0["label"] == "Финляндия" and d0["enroll_ssh"] is False
    # токен без записи в БД → enroll_ssh=True (дефолт), label=''
    d1 = next(d for d in out if d["token"] == "2a1b3ea928067c54fabbb4f3")
    assert d1["enroll_ssh"] is True and d1["label"] == ""


def test_oneliner():
    assert nt.oneliner("https://sihavpn.site/appaz-deploy", "244e7948321370f2f9fa317e") == \
        "curl -sSL https://sihavpn.site/appaz-deploy/244e7948321370f2f9fa317e/bootstrap.sh | bash"
    with pytest.raises(ValueError):
        nt.oneliner("https://h", "bad")


def test_valid_base_url():
    # пусто → валидно (означает «глобальный APPAZ_PUBLISH_BASE_URL»)
    assert nt.valid_base_url("")
    assert nt.valid_base_url(None)
    assert nt.valid_base_url("   ")
    # нормальные базы (с путём и без, с портом)
    assert nt.valid_base_url("https://hrump.cfd/appaz-deploy")
    assert nt.valid_base_url("https://sihavpn.site")
    assert nt.valid_base_url("http://node.example.com:8443/appaz-deploy")
    # мусор/инъекции → невалидно
    assert not nt.valid_base_url("ftp://x/y")
    assert not nt.valid_base_url("hrump.cfd/appaz-deploy")        # без схемы
    assert not nt.valid_base_url("https://x/appaz;rm -rf /")      # пробел/`;`
    assert not nt.valid_base_url("https://x/" + "a" * 400)        # слишком длинно


def test_host_of():
    # host из полной базы (для MASTER_API_HOST): схема/путь/userinfo убраны
    assert nt.host_of("https://hrump.cfd/appaz-deploy") == "hrump.cfd"
    assert nt.host_of("https://sihavpn.site") == "sihavpn.site"
    assert nt.host_of("http://node.example.com:8443/appaz-deploy") == "node.example.com:8443"
    assert nt.host_of("https://user@h.example/x") == "h.example"
    assert nt.host_of("") == ""
    assert nt.host_of("  https://h/x/y  ") == "h"


def test_merge_tokens_base_url():
    fs = ["244e7948321370f2f9fa317e", "2a1b3ea928067c54fabbb4f3"]
    db = [{"token": "244e7948321370f2f9fa317e", "label": "Бек-NL",
           "enroll_ssh": True, "base_url": "https://hrump.cfd/appaz-deploy"}]
    out = nt.merge_tokens(fs, db)
    d0 = next(d for d in out if d["token"] == "244e7948321370f2f9fa317e")
    assert d0["base_url"] == "https://hrump.cfd/appaz-deploy"
    # токен без записи в БД → base_url=''
    d1 = next(d for d in out if d["token"] == "2a1b3ea928067c54fabbb4f3")
    assert d1["base_url"] == ""


MASTER = "https://master.example.invalid/appaz-deploy"


def _publish(root, letter):
    import hashlib
    token = letter * 24
    folder = root / token
    folder.mkdir()
    key = b"ssh-ed25519 test-public-key"
    (folder / "backend_node_key.pub").write_bytes(key)
    (folder / "appaz-vpn.tar.gz.sha256").write_text("d"*64)
    (folder / "appaz-vpn.tar.gz").write_bytes(b"test")
    (folder / "bootstrap.sh").write_text(
        f'BASE_URL="{MASTER}/{token}"\n{"d"*64}\n{hashlib.sha256(key).hexdigest()}')
    return dict(token=token, base_url="", enroll_ssh=True)


def test_single_ssh_release_is_automatic(tmp_path):
    row = _publish(tmp_path, "b")
    other = _publish(tmp_path, "c")
    for excluded in (dict(other, enroll_ssh=False), dict(other, base_url="https://other.invalid/appaz-deploy")):
        assert nt.agent_release([row, excluded], tmp_path, MASTER) == MASTER + "/" + row["token"]


def test_multiple_releases_selected_default_wins(tmp_path):
    rows = [_publish(tmp_path, letter) for letter in "bc"]
    ref = nt.agent_ref(rows[1]["token"])
    assert nt.agent_release(rows, tmp_path, MASTER, ref) == MASTER + "/" + rows[1]["token"]


def test_multiple_releases_without_default_need_choice(tmp_path):
    rows = [_publish(tmp_path, letter) for letter in "bc"]
    with pytest.raises(ValueError, match="Токены нод") as err:
        nt.agent_release(rows, tmp_path, MASTER)
    assert all(row["token"] not in str(err.value) for row in rows)


@pytest.mark.parametrize("reason", ["deleted","unpublished","disabled","missing_key","wrong_key","checksum"])
def test_stale_default_never_falls_back_to_other_token(tmp_path, reason):
    rows = [_publish(tmp_path, letter) for letter in "bc"]
    token = rows[0]["token"]
    folder = tmp_path / token
    if reason == "deleted":
        rows.pop(0)
    elif reason == "unpublished":
        (folder / "bootstrap.sh").unlink()
    elif reason == "disabled":
        rows[0]["enroll_ssh"] = False
    elif reason == "missing_key":
        (folder / "backend_node_key.pub").unlink()
    elif reason == "wrong_key":
        (folder / "backend_node_key.pub").write_bytes(b"other")
    else:
        (folder / "appaz-vpn.tar.gz.sha256").write_text("0"*64)
    with pytest.raises(ValueError, match="недоступен") as err:
        nt.agent_release(rows, tmp_path, MASTER, nt.agent_ref(token))
    assert token not in str(err.value)
    assert nt.agent_release(rows, tmp_path, MASTER) == MASTER + "/" + rows[-1]["token"]


def test_no_eligible_publication(tmp_path):
    with pytest.raises(ValueError, match="Опубликуйте"):
        nt.agent_release([], tmp_path, MASTER)


def test_agent_default_db_and_handler(tmp_path):
    import os
    if os.getenv("DB_NAME") != "imperia_presets_test":
        pytest.skip("isolated PG only")
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import patch, AsyncMock
    from api import node_install
    from api.admin import node_tokens as routes, servers
    from stores import node_orchestrator as orch

    async def run():
        async with node_install.lifespan(node_install.app), node_install.app.state.db.acquire() as c, c.transaction():
            assert await c.fetchval("SELECT current_database()") == "imperia_presets_test"
            await c.execute("""CREATE TEMP TABLE node_tokens(token text PRIMARY KEY, label text,
                            enroll_ssh boolean, base_url text, password_hash text)""")
            for _ in range(2):
                await c.execute(nt.AGENT_DEFAULT_SCHEMA.replace("CREATE TABLE", "CREATE TEMP TABLE"))
            @asynccontextmanager
            async def acquire():
                yield c
            pool = SimpleNamespace(acquire=acquire)
            request = SimpleNamespace(state=SimpleNamespace(owner_authenticated=True),
                                      app=SimpleNamespace(state=SimpleNamespace(db=pool)))
            for letter in "bc":
                row = _publish(tmp_path, letter)
                await nt.upsert(c, row["token"])
            ref = nt.agent_ref(row["token"])
            settings = SimpleNamespace(APPAZ_PUBLISH_DIR_BASE=str(tmp_path), APPAZ_PUBLISH_BASE_URL=MASTER,
                                       APPAZ_REPO_DIR="", NODE_SSH_TIMEOUT=12, NODE_DEPLOY_BASE_URL="ignore",
                                       NODE_PROVISION_TIMEOUT=150, NODE_SSH_CONNECT_TIMEOUT=12)
            from stores import project_settings
            with (patch.object(routes, "config", settings), patch.object(orch, "config", settings),
                  patch.object(project_settings, "publish_base", AsyncMock(return_value=MASTER)),
                  patch.object(routes.audit_log, "log_action", AsyncMock()) as audit,
                  patch.object(orch.db, "get_pool", AsyncMock(return_value=pool)),
                  patch.object(orch.server_store, "list_servers", AsyncMock(return_value=[
                      dict(id=2,name="qa",host="node.invalid",is_active=True)])),
                  patch.object(orch.node_ssh, "run", AsyncMock(return_value=SimpleNamespace(
                      ok=True,data={},error=None))) as ssh,
                  patch.object(orch, "update_bek_agents_all", AsyncMock()) as cascade):
                request.json = AsyncMock(return_value={"ref": ref})
                request.state.owner_authenticated = False
                assert (await routes.api_agent_default(request)).status_code == 401
                request.state.owner_authenticated = True
                assert (await servers.api_nodes_update_agents(request))["code"] == "select_agent_token"
                ssh.assert_not_awaited()
                cascade.assert_not_awaited()
                assert (await routes.api_agent_default(request))["status"] == "ok"
                assert await nt.get_agent_default(c) == ref
                assert row["token"] not in str(audit.await_args)
                listing = await routes.api_node_tokens_list(request)
                assert listing["agent_default"] == ref and len(listing["items"]) == 2
                assert (await orch.update_all_agents())["updated"] == 1
                assert ssh.await_args.args[2] == MASTER + "/" + row["token"]
                (tmp_path / row["token"] / "backend_node_key.pub").unlink()
                assert (await routes.api_agent_default(request))["status"] == "error"
                assert (await servers.api_nodes_update_agents(request))["code"] == "select_agent_token"
                assert ssh.await_count == 1
                cascade.assert_not_awaited()
                request.json = AsyncMock(return_value={"ref": None})
                assert (await routes.api_agent_default(request))["status"] == "ok"
                assert await nt.get_agent_default(c) is None
                assert (await orch.update_all_agents())["updated"] == 1
    asyncio.run(run())
