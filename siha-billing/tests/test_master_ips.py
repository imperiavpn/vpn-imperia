"""Тесты чистой логики реестра IP мастера (`stores/master_ips.py`).

Инварианты: ≥1 валидный IP; один IP → обе галочки принудительно; ≥2 IP → ≥1 inbound
(куда ставить A-записи) И ≥1 outbound (выход в интернет). inbound — гейт авто-A-записей.
"""
from stores import master_ips as mip


def _row(ip, inb=True, outb=True):
    return {"ip": ip, "inbound": inb, "outbound": outb}


# ── normalize_and_validate ───────────────────────────────────────────────────
def test_empty_rejected():
    ok, err, norm = mip.normalize_and_validate([])
    assert ok is False and norm == [] and err


def test_single_ip_forces_both_flags():
    ok, err, norm = mip.normalize_and_validate([_row("1.2.3.4", inb=False, outb=False)])
    assert ok is True
    assert norm[0]["inbound"] is True and norm[0]["outbound"] is True


def test_two_ips_ok():
    ok, err, norm = mip.normalize_and_validate([
        _row("1.1.1.1", inb=True, outb=False),
        _row("2.2.2.2", inb=False, outb=True)])
    assert ok is True and err == ""
    assert [r["ip"] for r in norm] == ["1.1.1.1", "2.2.2.2"]


def test_no_inbound_rejected():
    ok, err, _ = mip.normalize_and_validate([
        _row("1.1.1.1", inb=False, outb=True),
        _row("2.2.2.2", inb=False, outb=True)])
    assert ok is False and "входящ" in err.lower()


def test_no_outbound_rejected():
    ok, err, _ = mip.normalize_and_validate([
        _row("1.1.1.1", inb=True, outb=False),
        _row("2.2.2.2", inb=True, outb=False)])
    assert ok is False and "исходящ" in err.lower()


def test_invalid_ip_dropped():
    ok, err, norm = mip.normalize_and_validate([
        _row("1.1.1.1"), _row("not-an-ip"), _row("2.2.2.2")])
    assert ok is True
    assert [r["ip"] for r in norm] == ["1.1.1.1", "2.2.2.2"]


def test_dedup_preserves_first():
    ok, _e, norm = mip.normalize_and_validate([
        _row("1.1.1.1", inb=True, outb=True),
        _row("1.1.1.1", inb=False, outb=False),
        _row("2.2.2.2")])
    assert [r["ip"] for r in norm] == ["1.1.1.1", "2.2.2.2"]
    assert norm[0]["inbound"] is True   # первая запись победила


def test_all_invalid_rejected():
    ok, err, norm = mip.normalize_and_validate([_row("x"), _row("y")])
    assert ok is False and norm == []


def test_ipv6_accepted():
    ok, _e, norm = mip.normalize_and_validate([_row("2a00:1450:4010::1")])
    assert ok is True and norm[0]["ip"] == "2a00:1450:4010::1"


# ── inbound_ips / outbound_ips ───────────────────────────────────────────────
def test_inbound_ips_filter():
    rows = [_row("1.1.1.1", inb=True, outb=False),
            _row("2.2.2.2", inb=False, outb=True),
            _row("3.3.3.3", inb=True, outb=True)]
    assert mip.inbound_ips(rows) == ["1.1.1.1", "3.3.3.3"]
    assert mip.outbound_ips(rows) == ["2.2.2.2", "3.3.3.3"]


def test_inbound_ips_skips_invalid():
    rows = [_row("1.1.1.1", inb=True), _row("bad", inb=True)]
    assert mip.inbound_ips(rows) == ["1.1.1.1"]
