"""Ф2: правка подключения ШАБЛОНА применяется в /sub по маркеру @tpl.

Проверяем xray_api._effective_client_stream: резолв источника (manual пер-инбаунд /
правка шаблона по @tpl / нода-дефолт) + гейт транспорта ТОЛЬКО для ручной правки.
Карту шаблонов кладём в contextvar _TEMPLATE_CS_MAP (как на боевой сборке). тест=бой.
"""
from __future__ import annotations

from panel import xray_api as xa


def _inb(remark: str, net: str = "grpc") -> dict:
    return {"id": 1, "remark": remark, "streamSettings": f'{{"network":"{net}"}}'}


def test_template_edit_applied_by_tpl_marker():
    token = xa._TEMPLATE_CS_MAP.set({5: '{"network":"ws","security":"tls"}'})
    try:
        # нет пер-инбаунд правки → наследуем правку шаблона 5 (БЕЗ гейта транспорта,
        # хотя live=grpc — шаблон однозначен по @tpl)
        ss = xa._effective_client_stream({}, _inb("NL ws | @tpl5"))
        assert ss.get("network") == "ws" and ss.get("security") == "tls"
        # нет @tpl в remark → шаблон НЕ наследуется → нода-дефолт
        assert xa._effective_client_stream({}, _inb("plain ws")) == {}
        # @tpl другого шаблона (нет в карте) → нет правки
        assert xa._effective_client_stream({}, _inb("x | @tpl9")) == {}
    finally:
        xa._TEMPLATE_CS_MAP.reset(token)


def test_manual_override_beats_template_and_transport_gated():
    token = xa._TEMPLATE_CS_MAP.set({5: '{"network":"ws"}'})
    try:
        inbound = _inb("NL | @tpl5", net="grpc")
        # manual-правка важнее шаблона; транспорт совпадает (grpc==grpc) → применяется
        ov = {"client_stream_mode": "manual", "client_stream_json": '{"network":"grpc","security":"reality"}'}
        ss = xa._effective_client_stream(ov, inbound)
        assert ss.get("network") == "grpc" and ss.get("security") == "reality"
        # manual-правка ЧУЖОГО транспорта (ws) на live grpc → гейт режет → {}
        ov2 = {"client_stream_mode": "manual", "client_stream_json": '{"network":"ws"}'}
        assert xa._effective_client_stream(ov2, inbound) == {}
    finally:
        xa._TEMPLATE_CS_MAP.reset(token)


def test_modes_template_and_default():
    token = xa._TEMPLATE_CS_MAP.set({5: '{"network":"ws"}'})
    try:
        inbound = _inb("NL | @tpl5")
        # mode=template → правка шаблона
        assert xa._effective_client_stream({"client_stream_mode": "template"}, inbound).get("network") == "ws"
        # mode=default → нода-дефолт (игнор шаблона)
        assert xa._effective_client_stream({"client_stream_mode": "default"}, inbound) == {}
    finally:
        xa._TEMPLATE_CS_MAP.reset(token)


def test_empty_map_is_legacy_manual_only():
    # Пустая карта (флаг off / нет правок шаблонов) → только ручная правка, шаблон не тянется
    token = xa._TEMPLATE_CS_MAP.set({})
    try:
        inbound = _inb("NL | @tpl5")
        assert xa._effective_client_stream({}, inbound) == {}
        ov = {"client_stream_json": '{"network":"grpc"}'}      # легаси manual (NULL mode)
        assert xa._effective_client_stream(ov, inbound).get("network") == "grpc"
    finally:
        xa._TEMPLATE_CS_MAP.reset(token)
