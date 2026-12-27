"""Таймауты панель-вызовов (`panel/xray_api`): config-driven (без хардкода) + КОРОТКИЙ
connect для сборки /sub (мёртвая дальняя панель отваливается быстро, живая-но-медленная
дочитывается). Чистые хелперы — тест=бой."""
import core.config as cfg
from panel import xray_api as x


def test_pos_float():
    assert x._pos_float("3", 1.0) == 3.0
    assert x._pos_float(2.5, 1.0) == 2.5
    assert x._pos_float(-1, 4.0) == 4.0       # ≤0 → default
    assert x._pos_float(0, 4.0) == 4.0
    assert x._pos_float(None, 6.0) == 6.0
    assert x._pos_float("junk", 6.0) == 6.0


def test_build_panel_timeout_parity():
    t = x.build_panel_timeout(2.0, 6.0)
    assert t.connect == 2.0 and t.read == 6.0
    assert t.write == 6.0 and t.pool == 2.0   # паритет с прежним HTTP_TIMEOUT (write=read, pool=connect)


def test_default_panel_timeout_from_config(monkeypatch):
    monkeypatch.setattr(cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", 3.0, raising=False)
    monkeypatch.setattr(cfg, "XRAY_PANEL_READ_TIMEOUT_SEC", 7.0, raising=False)
    t = x._default_panel_timeout()
    assert t.connect == 3.0 and t.read == 7.0


def test_default_panel_timeout_fallback_on_garbage(monkeypatch):
    monkeypatch.setattr(cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", "x", raising=False)
    monkeypatch.setattr(cfg, "XRAY_PANEL_READ_TIMEOUT_SEC", -1, raising=False)
    t = x._default_panel_timeout()
    assert t.connect == x.HTTP_TIMEOUT.connect and t.read == x.HTTP_TIMEOUT.read


def test_sub_links_timeout_short_connect(monkeypatch):
    monkeypatch.setattr(cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", 4.0, raising=False)
    monkeypatch.setattr(cfg, "XRAY_PANEL_READ_TIMEOUT_SEC", 6.0, raising=False)
    monkeypatch.setattr(cfg, "SUB_LINKS_CONNECT_TIMEOUT_SEC", 2.0, raising=False)
    t = x._sub_links_timeout()
    assert t.connect == 2.0       # короткий connect для /sub
    assert t.read == 6.0          # read как общий — живая-но-медленная нода дочитывается


def test_sub_links_timeout_never_longer_than_default(monkeypatch):
    # SUB_LINKS больше общего connect → берём общий (min), /sub connect не длиннее общего.
    monkeypatch.setattr(cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", 3.0, raising=False)
    monkeypatch.setattr(cfg, "XRAY_PANEL_READ_TIMEOUT_SEC", 6.0, raising=False)
    monkeypatch.setattr(cfg, "SUB_LINKS_CONNECT_TIMEOUT_SEC", 10.0, raising=False)
    assert x._sub_links_timeout().connect == 3.0


def test_sub_links_timeout_garbage_falls_back_to_default_connect(monkeypatch):
    monkeypatch.setattr(cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", 4.0, raising=False)
    monkeypatch.setattr(cfg, "SUB_LINKS_CONNECT_TIMEOUT_SEC", "junk", raising=False)
    # мусор → фолбэк base.connect (4.0), min(4,4)=4 → спец-среза нет, но не падаем
    assert x._sub_links_timeout().connect == 4.0


def test_panel_timeout_override_contextvar(monkeypatch):
    monkeypatch.setattr(cfg, "XRAY_PANEL_CONNECT_TIMEOUT_SEC", 4.0, raising=False)
    monkeypatch.setattr(cfg, "XRAY_PANEL_READ_TIMEOUT_SEC", 6.0, raising=False)
    assert x._panel_timeout().connect == 4.0        # без override → дефолт
    tok = x._PANEL_TIMEOUT_OVERRIDE.set(x.build_panel_timeout(1.5, 5.0))
    try:
        assert x._panel_timeout().connect == 1.5    # override виден
    finally:
        x._PANEL_TIMEOUT_OVERRIDE.reset(tok)
    assert x._panel_timeout().connect == 4.0        # reset вернул дефолт
