"""Regressions for the offline profile and the local-only release boundary."""
import json
import socket
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

import check_package
import local
from core import config, imperia, offline, business_settings as bs
from stores import config_files


def test_foreign_env_cannot_override_local_settings(monkeypatch, tmp_path):
    for key in ["DB_HOST", "REDIS_HOST", "BOT_TOKEN", "SERVER_COUNT", "SERVER1_HOST",
                "PROXY_URL", "CABINET_BASE_URL", "SMTP_HOST", "APPAZ_PUBLISH_BASE_URL"]:
        monkeypatch.setenv(key, "external.invalid")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    (tmp_path / "BOT_TOKEN").write_text("foreign")
    assert config._secret("BOT_TOKEN") is None
    assert config._env("CABINET_BASE_URL") == imperia.SITE
    assert config.DB_HOST == config.REDIS_HOST == "127.0.0.1"
    assert config.DB_PORT == 55433 and config.REDIS_PORT == 56380
    assert config.DB_NAME == "vpn_imperia_test" and config.DB_USER == "imperia_app"
    assert not config.SERVERS and not config.PROXY_URL
    assert not config.BOT_TOKEN and not config.SUPPORT_BOT_TOKEN
    assert not config.PAYMENT_RECONCILE_ENABLED and not config.NODE_SSH_ENABLED
    assert not config.SUB_EXEMPT_IPS and not config.SUB_JSON_DECOY_URI
    assert not config.APPAZ_PUBLISH_BASE_URL
    assert config.SERVICE_NAME == "VPN Imperia"
    assert (config.BOT_USERNAME, config.SUPPORT_BOT_USERNAME) == (
        "test_my_vpnbot", "test_my_supportbot")


@pytest.mark.parametrize("data", [
    {"DB_HOST": "external.invalid"}, {"CABINET_BASE_URL": "https://external.invalid"},
    {"NODE_SSH_ENABLED": True}, {"PAYMENT_RECONCILE_ENABLED": True},
    {"SUPPORT_URL": "https://outside.invalid"}, {"SUB_EXEMPT_IPS": "192.0.2.1"},
    {"NODE_DEPLOY_BASE_URL": "file:///tmp/x"}, {"SUB_JSON_DECOY_URI": "untrusted"},
    {"SERVER_COUNT": 1}, {"PROXY_URL": "http://outside.invalid"},
])
def test_admin_and_reload_reject_foreign_targets(tmp_path, monkeypatch, data):
    path = tmp_path / "business_settings.json"
    monkeypatch.setattr(config_files, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(bs, "PATH", path)
    monkeypatch.setattr(bs, "_settings", {})
    monkeypatch.setattr(bs, "_loaded", True)
    previous = '{"MIN_TOPUP_AMOUNT": 17}'
    config_files.save_file(path.name, previous)
    bs.reload()
    with pytest.raises(ValueError):
        config_files.save_file(path.name, json.dumps(data))
    assert path.read_text() == previous
    path.write_text(json.dumps({**data, "MIN_TOPUP_AMOUNT": 99}))
    bs.reload()
    assert bs.get_int("MIN_TOPUP_AMOUNT", 0) == 17


def test_startup_rejects_foreign_routing(tmp_path, monkeypatch):
    core = tmp_path / "siha-billing/core"
    core.mkdir(parents=True)
    monkeypatch.setattr(imperia, "ROOT", tmp_path)
    (core / "routing_pool.json").write_text('{"Geoipurl":"https://external.invalid"}')
    with pytest.raises(ValueError):
        imperia.validate_local_files()


def test_offline_process_boundary(expected_denials):
    assert offline.is_unit_test()
    expected_denials.update({"socket.getaddrinfo": 1, "subprocess.Popen": 1})
    with pytest.raises(PermissionError):
        socket.getaddrinfo("outside.invalid", 443)
    with pytest.raises(PermissionError):
        offline.check_target("127.0.0.1", 5432)
    with pytest.raises(PermissionError):
        offline.check_target("192.0.2.1", 443)
    with pytest.raises(PermissionError):
        subprocess.run(["imperia-test-disabled-exec"], check=True)


def test_no_inherited_files_in_bundle():
    paths = {p.relative_to(check_package.BASE).as_posix() for p in check_package.package_paths()}
    assert {"scripts/001_imperia.sql", "scripts/002_subscriptions.sql",
            "scripts/003_checkout.sql", "scripts/004_billing.sql", "scripts/005_devices.sql", "scripts/006_draws.sql", "scripts/007_admin_access.sql", "scripts/008_api.sql", "local.py", "core/imperia.py"} <= paths
    assert not any(p.startswith(("scripts/systemd/", "tests/", "scripts/ops/", ".env"))
                   or p.endswith(".md") for p in paths)
    with pytest.raises(ValueError):
        check_package.check_text("sample", "https://siha" + "vpn.site")


def test_redis_files_are_profile_specific(tmp_path, monkeypatch):
    monkeypatch.setattr(imperia, "ROOT", tmp_path)
    home = tmp_path / ".imperia/test"
    monkeypatch.setattr(imperia, "HOME", home)
    monkeypatch.setattr(local, "KEYS", home / "secrets")
    local.prepare()
    password = imperia.secret("REDIS_PASSWORD")
    assert password and password != imperia.secret("DB_PASS")
    local.prepare()
    assert password == imperia.secret("REDIS_PASSWORD")
    lines = (home / "redis/redis.conf").read_text().splitlines()
    assert "bind 127.0.0.1" in lines and "protected-mode yes" in lines
    assert f"port {imperia.REDIS_PORT}" in lines and f"requirepass {password}" in lines
    assert "databases 5" in lines and "appendonly no" in lines and 'save ""' in lines


@pytest.mark.asyncio
async def test_clients_agree_on_isolated_redis():
    from core import arq_client, redis_store
    from stores import sub_cache
    from workers.arq_worker import WorkerSettings

    assert [job.coroutine.__name__ for job in WorkerSettings.cron_jobs] == ["maintain_devices"]
    assert await arq_client.enqueue("reconcile_pending_payments") is None
    for client in (arq_client._redis_settings(), WorkerSettings.redis_settings):
        assert (client.host, client.port, client.password) == (
            imperia.HOST, imperia.REDIS_PORT, config.REDIS_PASSWORD)
    for client in (redis_store.create_pubsub_client(), await redis_store.get_redis(),
                   await sub_cache._get_redis()):
        kw = client.connection_pool.connection_kwargs
        assert (kw["host"], kw["port"], kw["password"]) == (
            imperia.HOST, imperia.REDIS_PORT, config.REDIS_PASSWORD)
    assert {config.REDIS_DB_ARQ, config.REDIS_DB_SESSIONS, config.REDIS_DB_RATELIMIT,
            config.REDIS_DB_SUB_CACHE, config.REDIS_DB_BOT_FSM} == set(range(5))


@pytest.mark.asyncio
async def test_migration_refuses_unmarked_database():
    from scripts import migrate

    conn = MagicMock()
    conn.fetchval = AsyncMock(return_value=False)
    conn.execute = AsyncMock()
    with pytest.raises(RuntimeError, match="local migration"):
        await migrate.migrate(conn)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_web_and_worker_lifetimes_with_synthetic_data(monkeypatch):
    import httpx
    from api import web
    from core import db
    from workers import arq_worker

    pool = AsyncMock()
    monkeypatch.setattr(db, "create_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(db, "get_pool", AsyncMock(return_value=pool))
    for module in (web.bc, web.sub_settings, bs):
        monkeypatch.setattr(module, "start_subscriber", lambda: None)
    monkeypatch.setattr(web.site_content_store, "start_invalidation_listener", AsyncMock())
    ctx = {}
    async with web.lifespan(web.app):
        await arq_worker.startup(ctx)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web.app),
                                     base_url=imperia.SITE) as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.post("/api/node-notify")).status_code == 403
        await arq_worker.shutdown(ctx)
    pool.acquire.assert_not_called()
    pool.execute.assert_not_called()


@pytest.mark.asyncio
async def test_admin_rejects_bad_target_before_invalidation(monkeypatch, tmp_path):
    from api.admin import dashboard

    monkeypatch.setattr(config_files, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(dashboard, "_is_authed", lambda request: True)
    notify = AsyncMock()
    monkeypatch.setattr(bs, "invalidate_global", notify)
    request = MagicMock()
    request.json = AsyncMock(return_value={
        "name": "business_settings.json",
        "content": '{"BOT_URL": "https://outside.invalid"}',
    })
    result = await dashboard.api_config_file_save(request)
    assert result["status"] == "error"
    assert not (tmp_path / "business_settings.json").exists()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_bot_polling_or_webhook_changes(monkeypatch):
    from bot import bot, support_bot, tg_session

    build = AsyncMock()
    monkeypatch.setattr(tg_session, "make_bot", build)
    await bot.main()
    await support_bot.main()
    build.assert_not_awaited()


@pytest.mark.asyncio
async def test_application_refuses_wrong_database():
    from core import db

    conn = AsyncMock()
    conn.fetchval.return_value = False
    with pytest.raises(RuntimeError, match="selected VPN Imperia"):
        await db._check_profile(conn)


def test_current_settings_file_cannot_escape_profile():
    assert config_files._safe_path("business_settings.json") == str(bs.PATH)
    assert bs.PATH.parent == imperia.HOME


def test_connected_sendmsg_validates_actual_peer(monkeypatch):
    peer = MagicMock()
    allowed = (imperia.HOST, imperia.REDIS_PORT)
    peer.getpeername.return_value = allowed
    with pytest.raises(PermissionError):
        offline._check_event("socket.sendmsg", (peer, None))  # tests deny even local storage
    monkeypatch.setattr(offline, "_TARGETS", {allowed})
    offline._check_event("socket.sendmsg", (peer, None))
    with pytest.raises(PermissionError):
        offline._check_event("socket.sendmsg", (peer, ("192.0.2.1", 443)))
    for address in (("192.0.2.1", 443), (imperia.HOST, 6379), "/tmp/example"):
        peer.getpeername.return_value = address
        with pytest.raises(PermissionError):
            offline._check_event("socket.sendmsg", (peer, None))
    peer.getpeername.side_effect = OSError("not connected")
    with pytest.raises(PermissionError):
        offline._check_event("socket.sendmsg", (peer, None))
