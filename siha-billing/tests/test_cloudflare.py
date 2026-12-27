"""Тесты чистой логики core/cloudflare (2.4-CF). Сеть/CF API не нужны —
reconcile/zone/summary чистые, боевой пуш считает план ЭТИМИ функциями (тест=бой)."""
from core import cloudflare as cf


# ── zone_candidates ──────────────────────────────────────────────────────────
def test_zone_candidates_subdomain_most_specific_first():
    assert cf.zone_candidates("cdn1.siha.one") == ["cdn1.siha.one", "siha.one"]


def test_zone_candidates_apex():
    assert cf.zone_candidates("siha.one") == ["siha.one"]


def test_zone_candidates_deep():
    assert cf.zone_candidates("a.b.c.example.com") == [
        "a.b.c.example.com", "b.c.example.com", "c.example.com", "example.com"]


def test_zone_candidates_normalizes_and_rejects_bare_label():
    assert cf.zone_candidates(" SIHA.ONE. ") == ["siha.one"]
    assert cf.zone_candidates("localhost") == []
    assert cf.zone_candidates("") == []


# ── reconcile_a_records ──────────────────────────────────────────────────────
def test_reconcile_all_new_create():
    r = cf.reconcile_a_records(["1.1.1.1", "2.2.2.2"], [], proxied=False)
    assert r["create"] == ["1.1.1.1", "2.2.2.2"]
    assert r["update"] == [] and r["delete"] == [] and r["unchanged"] == []


def test_reconcile_unchanged_when_matching_and_same_proxied():
    existing = [{"id": "a", "content": "1.1.1.1", "proxied": False}]
    r = cf.reconcile_a_records(["1.1.1.1"], existing, proxied=False)
    assert r["unchanged"] == ["1.1.1.1"]
    assert r["create"] == [] and r["update"] == [] and r["delete"] == []


def test_reconcile_delete_stale_ip():
    existing = [{"id": "a", "content": "9.9.9.9", "proxied": False}]
    r = cf.reconcile_a_records(["1.1.1.1"], existing, proxied=False)
    assert r["create"] == ["1.1.1.1"]
    assert r["delete"] == [{"id": "a", "content": "9.9.9.9"}]


def test_reconcile_update_on_proxied_mismatch():
    existing = [{"id": "a", "content": "1.1.1.1", "proxied": True}]
    r = cf.reconcile_a_records(["1.1.1.1"], existing, proxied=False)
    assert r["update"] == [{"id": "a", "ip": "1.1.1.1", "proxied": False}]
    assert r["create"] == [] and r["delete"] == [] and r["unchanged"] == []


def test_reconcile_dedup_duplicate_existing_ip():
    existing = [
        {"id": "a", "content": "1.1.1.1", "proxied": False},
        {"id": "b", "content": "1.1.1.1", "proxied": False},   # дубль → снять b
    ]
    r = cf.reconcile_a_records(["1.1.1.1"], existing, proxied=False)
    assert r["unchanged"] == ["1.1.1.1"]
    assert r["delete"] == [{"id": "b", "content": "1.1.1.1"}]


def test_reconcile_empty_desired_deletes_all():
    existing = [{"id": "a", "content": "1.1.1.1", "proxied": False}]
    r = cf.reconcile_a_records([], existing, proxied=False)
    assert r["delete"] == [{"id": "a", "content": "1.1.1.1"}]
    assert r["create"] == [] and r["update"] == [] and r["unchanged"] == []


def test_reconcile_desired_dedup_and_blank_ignored():
    r = cf.reconcile_a_records(["1.1.1.1", " ", "1.1.1.1", "2.2.2.2"], [], proxied=True)
    assert r["create"] == ["1.1.1.1", "2.2.2.2"]


# ── summary_line ─────────────────────────────────────────────────────────────
def test_summary_line_error_passthrough():
    assert cf.summary_line({"error": "CF_API_TOKEN не задан"}) == "CF_API_TOKEN не задан"


def test_summary_line_dry_run_counts():
    s = cf.summary_line({"zone": "siha.one", "dry_run": True,
                         "plan": {"create": ["1.1.1.1"], "update": [], "delete": ["9.9.9.9"],
                                  "unchanged": ["2.2.2.2"]}})
    assert "Зона siha.one" in s and "создать 1" in s and "удалить 1" in s and "(dry-run)" in s


def test_summary_line_applied():
    s = cf.summary_line({"zone": "siha.one", "dry_run": False, "applied": True,
                         "plan": {"create": [], "update": [], "delete": [], "unchanged": ["1.1.1.1"]}})
    assert "применено" in s


# ── reconcile_cname (cdn → CNAME на внешний CDN) ─────────────────────────────
def test_reconcile_cname_create_when_absent():
    r = cf.reconcile_cname("cdn.prov.net", [], proxied=False)
    assert r["create"] == ["cdn.prov.net"]
    assert r["update"] == [] and r["delete"] == [] and r["unchanged"] == []


def test_reconcile_cname_unchanged_when_matches():
    existing = [{"id": "c", "type": "CNAME", "content": "cdn.prov.net", "proxied": False}]
    r = cf.reconcile_cname("cdn.prov.net", existing, proxied=False)
    assert r["unchanged"] == ["cdn.prov.net"]
    assert r["create"] == [] and r["update"] == [] and r["delete"] == []


def test_reconcile_cname_update_on_target_change():
    existing = [{"id": "c", "type": "CNAME", "content": "old.prov.net", "proxied": False}]
    r = cf.reconcile_cname("new.prov.net", existing, proxied=False)
    assert r["update"] == [{"id": "c", "target": "new.prov.net", "proxied": False}]


def test_reconcile_cname_update_on_proxied_change():
    existing = [{"id": "c", "type": "CNAME", "content": "cdn.prov.net", "proxied": False}]
    r = cf.reconcile_cname("cdn.prov.net", existing, proxied=True)
    assert r["update"] == [{"id": "c", "target": "cdn.prov.net", "proxied": True}]


def test_reconcile_cname_deletes_conflicting_a_records():
    existing = [
        {"id": "a1", "type": "A", "content": "1.1.1.1", "proxied": False},
        {"id": "a2", "type": "A", "content": "2.2.2.2", "proxied": False},
    ]
    r = cf.reconcile_cname("cdn.prov.net", existing, proxied=False)
    assert r["create"] == ["cdn.prov.net"]
    assert sorted(d["id"] for d in r["delete"]) == ["a1", "a2"]   # A снесены (несовместимы с CNAME)


def test_reconcile_cname_trailing_dot_and_case():
    existing = [{"id": "c", "type": "CNAME", "content": "CDN.Prov.Net.", "proxied": False}]
    r = cf.reconcile_cname("cdn.prov.net", existing, proxied=False)
    assert r["unchanged"] == ["cdn.prov.net"]   # сравнение без точки и регистра


# ── reconcile_a_records снимает CNAME при переключении обратно на A ───────────
def test_reconcile_a_deletes_stray_cname():
    existing = [{"id": "c", "type": "CNAME", "content": "old.prov.net", "proxied": False}]
    r = cf.reconcile_a_records(["1.1.1.1"], existing, proxied=False)
    assert r["create"] == ["1.1.1.1"]
    assert r["delete"] == [{"id": "c", "content": "old.prov.net"}]   # CNAME снят (несовместим с A)


# ── records_to_delete (снятие edge-домена: только A/CNAME, чужое не трогаем) ──
def test_records_to_delete_only_a_and_cname():
    existing = [
        {"id": "a1", "type": "A", "content": "1.1.1.1"},
        {"id": "c1", "type": "CNAME", "content": "x.prov.net"},
        {"id": "t1", "type": "TXT", "content": "v=spf1 ..."},     # не трогаем
        {"id": "m1", "type": "MX", "content": "mail.example"},    # не трогаем
        {"id": "q1", "type": "AAAA", "content": "::1"},           # не трогаем
    ]
    got = {r["id"] for r in cf.records_to_delete(existing)}
    assert got == {"a1", "c1"}


def test_records_to_delete_defaults_missing_type_to_a():
    # CF иногда отдаёт запись без явного type — считаем A (историческое поведение).
    assert [r["id"] for r in cf.records_to_delete([{"id": "a", "content": "1.1.1.1"}])] == ["a"]


def test_records_to_delete_empty_is_empty():
    assert cf.records_to_delete([]) == []
    assert cf.records_to_delete(None) == []
