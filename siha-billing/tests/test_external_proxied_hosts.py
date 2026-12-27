"""Тест выбора хостов, которые external HTTP-клиент гонит через PROXY_URL.

api.telegram.org в РФ недоступен напрямую → уведомления (notify_user →
_send_telegram) без прокси падали в ConnectTimeout и молча уходили в
email-fallback. Флаг PROXY_TELEGRAM_API (дефолт True) заворачивает TG API
в тот же прокси, что и бот.
"""
from __future__ import annotations

from core.http_client import _external_proxied_hosts


def test_no_proxy_means_no_mounts():
    # Без PROXY_URL все external ходят напрямую — поведение не меняется.
    assert _external_proxied_hosts("", True) == []
    assert _external_proxied_hosts("", False) == []


def test_proxy_with_telegram_default():
    hosts = _external_proxied_hosts("http://user:pass@host:port", True)
    assert "challenges.cloudflare.com" in hosts
    assert "api.telegram.org" in hosts


def test_proxy_without_telegram():
    hosts = _external_proxied_hosts("http://user:pass@host:port", False)
    assert hosts == ["challenges.cloudflare.com"]
    assert "api.telegram.org" not in hosts
