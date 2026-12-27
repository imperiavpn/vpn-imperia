"""Тесты чистой логики pre-flight проверки нод edge-домена (stores/edge_preflight)."""
from stores import edge_preflight as ep


def test_probe_path_by_purpose():
    assert ep.probe_path("site", "b4dcf197") == "/"
    assert ep.probe_path("tg_app", "b4dcf197") == "/"
    # sub/cdn → путь подписки + маркер (мастер вернёт 404 — это ОК)
    assert ep.probe_path("sub", "b4dcf197") == "/b4dcf197/__preflight"
    assert ep.probe_path("cdn", "b4dcf197") == "/b4dcf197/__preflight"
    # битый SUB_PATH → легаси /sub/ (как в edge_proxy.proxy_location)
    assert ep.probe_path("sub", "") == "/sub/__preflight"


def test_classify_ok_any_valid_http():
    # Любой 2xx/3xx/4xx = цепочка доказана (мастер ответил)
    for code in (200, 204, 301, 302, 400, 401, 403, 404):
        status, _ = ep.classify_probe(0, code)
        assert status == "ok", code


def test_classify_cert_fail_is_the_multiip_case():
    # curl rc=60 = «no alternative certificate subject name» (мульти-IP/битый серт)
    status, reason = ep.classify_probe(60, 0)
    assert status == "cert_fail"
    assert "серт" in reason.lower()
    # прочие SSL-коды тоже cert_fail
    for rc in (35, 51, 53, 54, 58, 59, 77, 83):
        assert ep.classify_probe(rc, 0)[0] == "cert_fail"


def test_classify_proxy_fail_502_503_504():
    for code in (502, 503, 504):
        status, reason = ep.classify_probe(0, code)
        assert status == "proxy_fail"
        assert str(code) in reason


def test_classify_unreachable():
    assert ep.classify_probe(7, 0)[0] == "unreachable"   # couldn't connect
    assert ep.classify_probe(28, 0)[0] == "unreachable"  # timeout
    assert ep.classify_probe(6, 0)[0] == "unreachable"   # couldn't resolve
    assert ep.classify_probe(-1, 0)[0] == "unreachable"  # нет curl


def test_classify_http_other_for_unexpected_5xx():
    status, _ = ep.classify_probe(0, 500)
    assert status == "http_other"       # 500 (не 502/503/504) — не наша петля, но и не ok


def test_summarize_all_ok():
    res = [{"status": "ok"}, {"status": "ok"}]
    s = ep.summarize(res)
    assert s == {"total": 2, "ok": 2, "fail": 0, "all_ok": True}


def test_summarize_with_failures():
    res = [{"status": "ok"}, {"status": "cert_fail"}, {"status": "proxy_fail"}]
    s = ep.summarize(res)
    assert s["total"] == 3 and s["ok"] == 1 and s["fail"] == 2
    assert s["all_ok"] is False


def test_summarize_empty_not_all_ok():
    # пусто → all_ok False (нечего ставить в DNS)
    assert ep.summarize([])["all_ok"] is False


def test_sort_results_problems_first():
    res = [
        {"ip": "1.1.1.1", "status": "ok", "is_master": False},
        {"ip": "2.2.2.2", "status": "cert_fail", "is_master": False},
        {"ip": "9.9.9.9", "status": "ok", "is_master": True},
    ]
    out = ep.sort_results(res)
    assert out[0]["status"] == "cert_fail"          # проблемная — первой
    assert out[-1]["is_master"] is True             # мастер последним среди ok
