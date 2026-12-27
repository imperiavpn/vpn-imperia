"""Тест чистой `xray_api._is_transient_panel_error` — классификация сбоя панели ноды
при получении ссылок: транзиентный таймаут/обрыв (ожидаемо для дальних/нагруженных нод,
само-лечится fail-soft → WARNING в журнал) vs реальная ошибка (ERROR).

Боевой кейс (окт-2026): журнал ошибок засорялся ConnectTimeout/ReadTimeout к дальним
панелям (US/NL/FI из Москвы) на 3с-таймауте. Фикс: раздельные connect/read таймауты
(HTTP_TIMEOUT) + понижение уровня транзиентных таймаутов до warning.
"""
import httpx

from panel import xray_api


def test_connect_timeout_is_transient():
    assert xray_api._is_transient_panel_error(httpx.ConnectTimeout("x")) is True


def test_read_timeout_is_transient():
    assert xray_api._is_transient_panel_error(httpx.ReadTimeout("x")) is True


def test_connect_error_is_transient():
    assert xray_api._is_transient_panel_error(httpx.ConnectError("refused")) is True


def test_pool_timeout_is_transient():
    assert xray_api._is_transient_panel_error(httpx.PoolTimeout("x")) is True


def test_builtin_timeout_and_connection_errors_transient():
    # asyncio.wait_for отдаёт TimeoutError; сокет-уровень — ConnectionError.
    assert xray_api._is_transient_panel_error(TimeoutError()) is True
    assert xray_api._is_transient_panel_error(ConnectionError()) is True


def test_logic_errors_not_transient():
    # Реальные (не сетевые) ошибки остаются ERROR.
    assert xray_api._is_transient_panel_error(ValueError("bad")) is False
    assert xray_api._is_transient_panel_error(KeyError("k")) is False
    assert xray_api._is_transient_panel_error(RuntimeError("boom")) is False
