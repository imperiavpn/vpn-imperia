from datetime import datetime, UTC
import json
import pytest


@pytest.mark.asyncio
async def test_error_log_legacy_utc(tmp_path, monkeypatch, caplog):
    from core import error_log as errors
    monkeypatch.setattr(errors,"LOG_DIR",str(tmp_path))
    path=tmp_path/"errors.jsonl"
    monkeypatch.setattr(errors,"LOG_FILE",str(path))
    monkeypatch.setattr(errors,"BACKUP_FILE",str(path)+".1")
    monkeypatch.setattr(errors,"utc_now",lambda:datetime(2026,12,27,17,0,tzinfo=UTC))
    path.write_text('broken\n'+json.dumps({"ts":"26.12.2026 18:00:00","level":"error"})+"\n")
    await errors.log_error("qa")
    entries=await errors.get_recent_errors()
    assert [r["ts"] for r in entries]==["2026-12-27T17:00:00+00:00","2026-12-26T18:00:00+00:00"]
    assert await errors.count_errors_since(24)==2
    assert "Malformed error log record" in caplog.text
    assert "26.12.2026 18:00:00" in path.read_text()


def test_broadcast_and_promo():
    from workers import broadcast
    from stores import promo_store
    from unittest.mock import patch
    with patch.dict(broadcast._state, {"started_at":1,"finished_at":None}):
        report=broadcast.get_progress()
        assert report["started_at"]=="1970-01-01T00:00:01+00:00"
        assert report["finished_at"] is None
    assert promo_store.parse_expires_at("2026-12-27T00:00:00+05:00").hour==19
    assert promo_store.parse_expires_at("1h").tzinfo==UTC
    with pytest.raises(ValueError):
        promo_store.parse_expires_at("2026-12-27T00:00:00")
