from datetime import datetime, timezone

from pennybot import settings
from pennybot.precursor import flow_top_four, session_now, top_min_dollar


def _row(sym, d1, turn=0.1):
    return {"symbol": sym, "dollar_1m": d1, "turnover_1m": turn, "live_m": {"ret15": 1.0}}


def test_session_now_follows_us_eastern_clock():
    utc = lambda h: datetime(2026, 11, 27, h, 0, tzinfo=timezone.utc)      # 11/27 미 동부 = UTC-5
    assert session_now(utc(3)) == "DAY"          # 22:00 ET
    assert session_now(utc(10)) == "PRE"         # 05:00 ET
    assert session_now(utc(16)) == "REGULAR"     # 11:00 ET
    assert session_now(utc(22)) == "AFTER"       # 17:00 ET


def test_top_min_dollar_is_per_session_and_read_from_settings(tmp_path):
    d = str(tmp_path)
    assert [top_min_dollar(d, s) for s in ("DAY", "PRE", "REGULAR", "AFTER")] == [1000, 3000, 10000, 10000]
    settings.save(d, {"top_min_dollar_1m": {"DAY": 700}})
    assert top_min_dollar(d, "DAY") == 700 and top_min_dollar(d, "PRE") == 3000


def test_flow_top_four_uses_the_session_floor():
    rows = [_row("A", 1500), _row("B", 800), _row("C", 12_000)]
    live = {"A", "B", "C"}
    assert set(flow_top_four(rows, live, set(), 1000)) == {"A", "C"}          # 데이마켓 $1,000: B($800)만 빠짐
    assert flow_top_four(rows, live, set(), 10_000) == ["C"]                  # 정규장 $10,000: C 만 남음
    assert set(flow_top_four(rows, live, set())) == {"C"}                     # 기준을 안 주면 예전 $1만
