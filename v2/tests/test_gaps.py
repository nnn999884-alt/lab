"""gaps 순수 함수 — 손으로 계산한 작은 입력 (난수·가짜 시장 데이터 없음)."""
from pennybot2.research import gaps


def test_market_days_ignores_none_and_partial_days():
    assert gaps.market_days({"2026-11-17": 500, "2026-11-16": 300, "2026-11-18": 299, None: 9999}) == ["2026-11-16", "2026-11-17"]


def test_missing_days():
    have = {"A": {"d1", "d3"}, "B": {"d1", "d2", "d3"}, "C": {"d1"}}
    assert gaps.missing_days(have, ["d1", "d2", "d3"]) == {"A": ["d2"]}      # B 는 빠진 날 없음, C 는 마지막 기록(d1) 뒤라 센 안 함


def test_build_jobs_order_filters_and_done():
    days = ["d1", "d2", "d3", "d4"]
    have = {"RUN": {"d1": 10, "d4": 10}, "BIG": {"d1": 400, "d3": 400}, "SMALL": {"d1": 50, "d4": 50}, "FULL": {"d1": 1, "d2": 1, "d3": 1, "d4": 1}}
    jobs = gaps.build_jobs(have, days, {"RUN"}, done={("RUN", "d3")})
    # 급등 이력 RUN 먼저(최근 날부터, d3 는 처리됨 → d2), 그다음 BIG(d2), SMALL(중앙값 50<100)·FULL(빠진 날 없음) 제외
    assert jobs == [("RUN", "d2"), ("BIG", "d2")]


def test_parse_rows_end_time_session_and_date_filter():
    rows = [
        {"date": "20261123", "loctime": "100000", "open": "1.0", "high": "1.2", "low": "0.9", "close": "1.1", "exevol": "500"},   # 월요일 10:00 ET 시작 → 끝 10:01 ET = 15:01Z, REGULAR
        {"date": "20261122", "loctime": "210000", "open": "2", "high": "2", "low": "2", "close": "2", "exevol": "7"},               # 일요일 밤 21:00 ET → 11/23 영업일의 데이마켓
        {"date": "20261120", "loctime": "100000", "open": "3", "high": "3", "low": "3", "close": "3", "exevol": "9"},               # 다른 영업일(11/20) → 버림
        {"date": "20261123", "loctime": "100100", "open": "x", "high": "1", "low": "1", "close": "1", "exevol": "1"},               # 값 깨짐 → 버림
    ]
    out = gaps.parse_rows(rows, "2026-11-23")
    assert [(r[1], r[2], r[3], r[4], r[8]) for r in out] == [
        ("2026-11-23T15:01:00+00:00", "2026-11-23", "REGULAR", 1.0, 500.0),
        ("2026-11-23T02:01:00+00:00", "2026-11-23", "DAY", 2.0, 7.0),
    ]


def test_exch_order_master_market_first_then_rest():
    assert gaps.exch_order("NYSE") == ["81", "82", "83"]
    assert gaps.exch_order("NASDAQ") == ["82", "81", "83"]
    assert gaps.exch_order("") == ["82", "81", "83"]          # 마스터에 없는 종목(AMEX 일 수 있음)은 전부 시도


def test_group_runs_merges_only_adjacent_days_of_same_symbol():
    days = ["d1", "d2", "d3", "d4", "d5"]
    jobs = [("A", "d5"), ("A", "d4"), ("A", "d2"), ("B", "d2"), ("B", "d1")]
    assert gaps.group_runs(jobs, days) == [("A", ["d5", "d4"]), ("A", ["d2"]), ("B", ["d2", "d1"])]      # A 의 d4→d2 는 d3 가 끼어 있어 분리
    assert gaps.group_runs([("A", "d5"), ("A", "d4"), ("A", "d3")], days, max_len=2) == [("A", ["d5", "d4"]), ("A", ["d3"])]


def test_parse_rows_accepts_several_days():
    rows = [{"date": "20261118", "loctime": "100000", "open": "1", "high": "2", "low": "1", "close": "2", "exevol": "5"},
            {"date": "20261119", "loctime": "100000", "open": "2", "high": "3", "low": "2", "close": "3", "exevol": "6"},
            {"date": "20261120", "loctime": "100000", "open": "3", "high": "3", "low": "3", "close": "3", "exevol": "7"}]
    got = gaps.parse_rows(rows, {"2026-11-18", "2026-11-19"})
    assert [r[2] for r in got] == ["2026-11-18", "2026-11-19"]


def test_build_jobs_skips_expensive_non_runners():
    have = {"BIG": {"d1": 500, "d3": 500}, "PEN": {"d1": 500, "d3": 500}, "RUN": {"d1": 500, "d3": 500}}
    price = {"BIG": 14.0, "PEN": 1.0, "RUN": 9.0}
    jobs = gaps.build_jobs(have, ["d1", "d2", "d3"], {"RUN"}, set(), price)
    assert sorted({s for s, _ in jobs}) == ["PEN", "RUN"]          # 5달러 넘는 BIG 은 제외, 급등 이력(RUN)은 가격과 무관하게 포함


def test_open_ro_merges_extra_without_touching_main(tmp_path):
    from pennybot2.core.store import Store, open_ro
    a, b = Store(tmp_path / "a.db"), Store(tmp_path / "b.db")
    a.put_bars([("X", "2026-11-17T15:00:00+00:00", "2026-11-17", "REGULAR", 1, 1, 1, 1, 10)])
    b.put_bars([("X", "2026-11-18T15:00:00+00:00", "2026-11-18", "REGULAR", 2, 2, 2, 2, 20)])
    a.db.close(); b.db.close()
    db = open_ro(tmp_path / "a.db", tmp_path / "b.db")
    assert [r[0] for r in db.execute("SELECT trade_date FROM bars_1m WHERE symbol='X' ORDER BY ts")] == ["2026-11-17", "2026-11-18"]
    assert open_ro(tmp_path / "a.db").execute("SELECT COUNT(*) FROM bars_1m").fetchone()[0] == 1      # extra 없으면 원본만
