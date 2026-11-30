"""단타맵 따라하기 (11/27): 고점 뒤 하락 표시 · 희석 최악 배수."""
from datetime import date, datetime, timedelta, timezone

from pennybot.collector.runner import Collector
from pennybot.collector.store import Store
from pennybot.dilution import Event


def _store(tmp_path, highs, start, name="m.db"):
    st = Store(str(tmp_path / name))
    rows = [{"symbol": "PENX", "ts": (start + timedelta(minutes=i)).isoformat(), "trade_date": "d", "session": "PRE",
             "open": c, "high": h, "low": c, "close": c, "volume": 100} for i, (h, c) in enumerate(highs)]
    st.put_bars(rows)
    return st


def test_from_high_reports_drop_after_peak(tmp_path):
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    start = now - timedelta(minutes=60)
    bars = [(1.0, 1.0)] * 10 + [(1.10, 1.08)] + [(1.0, 0.95)] * 40
    col = Collector.__new__(Collector)
    out = col._from_high(_store(tmp_path, bars, start), "PENX", 0.89, now)
    assert out and out.startswith("고점 $1.1 뒤") and "−" not in out and "-19%" in out


def test_from_high_silent_when_near_high_or_too_soon(tmp_path):
    now = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    start = now - timedelta(minutes=60)
    col = Collector.__new__(Collector)
    bars = [(1.0, 1.0)] * 10 + [(1.10, 1.08)] + [(1.0, 1.06)] * 40
    assert col._from_high(_store(tmp_path, bars, start), "PENX", 1.06, now) is None      # 고점 −3.6% → 조용
    st = _store(tmp_path, [(1.0, 1.0)] * 40 + [(1.5, 1.4)], now - timedelta(minutes=41), "m2.db")
    assert col._from_high(st, "PENX", 1.0, now - timedelta(seconds=30)) is None          # 방금 찍은 고점은 아직


def test_worst_dilution_counts_atm_equity_line_and_warrants():
    today = date(2026, 11, 27)
    evs = [Event("ATM_NEW", -1, "424B5", date(2025, 12, 8), "a", amount=4.2e6),
           Event("EQUITY_LINE", -1, "424B3", date(2026, 5, 6), "b", amount=10e6)]
    w = Collector._worst_dilution(evs, today, 0.52, {"warrants": 0}, 1.2e6)
    assert round(w) == round((14.2e6 / 0.52) / 1.2e6 * 100)                       # ≈ +2275%
    evs.append(Event("ATM_TERMINATED", 1, "8-K", date(2026, 6, 1), "c"))
    assert round(Collector._worst_dilution(evs, today, 0.52, {"warrants": 0}, 1.2e6)) == round(10e6 / 0.52 / 1.2e6 * 100)
    assert Collector._worst_dilution(evs, today, None, None, 1.2e6) is None


def test_reaccel_deep_pullback_fires_on_small_bounce_and_is_marked():
    from pennybot.precursor import REACCEL_DEEP_BOUNCE, REACCEL_DEEP_DROP, reaccel, reaccel_text
    bars = [("2026-11-27T13:00:00+00:00", 1.0, 1.0, 1.0, 1.0, 1000),
            ("2026-11-27T13:01:00+00:00", 1.0, 1.0, 0.65, 0.66, 1000),     # 고점 1.0 → 저점 0.65 (−35%)
            ("2026-11-27T13:02:00+00:00", 0.66, 0.68, 0.66, 0.68, 1000)]   # 저점에서 +4.5%
    assert reaccel(bars, "") is None                                        # 보통 조건(반등 10%)은 아직 (+4.5%)
    r = reaccel(bars, "", drop=REACCEL_DEEP_DROP, bounce=REACCEL_DEEP_BOUNCE)
    assert r and r["drop"] <= -30
    r["deep"] = True
    assert "깊은 눌림" in reaccel_text("PEN", None, r, None, "프리", 1)
    r["deep"] = False
    assert "깊은 눌림" not in reaccel_text("PEN", None, r, None, "프리", 1)


def test_d1_deep_pullback_limit_fills_only_when_price_drops_30pct_from_high():
    from pennybot.vstrat import STRATEGIES, plan
    st = STRATEGIES["D1"]
    base = "2026-11-27T14:{:02d}:00+00:00"
    bars = [(base.format(0), 1.0, 1.0, 1.0, 1.0, 1000),                      # 전날 종가 1.0
            (base.format(1), 1.0, 1.2, 1.0, 1.15, 100000),                     # +15% 신호 (거래대금 충분)
            (base.format(2), 1.15, 1.4, 1.15, 1.35, 50000),                    # 고점 1.4 (지정가 = 0.98)
            (base.format(3), 1.35, 1.35, 1.2, 1.25, 50000)]                    # 아직 안 닿음
    p = plan(bars, 1.0, None, st)
    assert p and p["fill_k"] is None and abs(p["limit"] - 1.4 * 0.7) < 1e-9
    bars.append((base.format(4), 1.25, 1.25, 0.95, 1.0, 50000))               # 0.98 아래로 → 체결
    p = plan(bars, 1.0, None, st)
    assert p["fill_k"] == 4 and abs(p["fill_px"] - 0.98) < 1e-9


def test_deep_limit_buys_at_current_ask_when_d1_signal_fires():
    """D1 신호(OPEN 행, 최근 3분)가 뜨면 그때 매도호가로 지정가 계획 (다른 모의 전략과 같은 방식). 너무 반등했거나 가격 밖이면 제외."""
    from datetime import date, datetime, timedelta, timezone
    from types import SimpleNamespace
    from pennybot.trading.deeplimit import DeepLimit

    now = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)
    opened = (now - timedelta(seconds=30)).isoformat()
    seen = {}

    def q(sql, args=()):
        if "FROM vsignals" in sql:
            seen["sql"] = sql
            return [("PEN", 0.98, opened, "신호", 1.4), ("UP", 0.50, opened, "신호", 1.0), ("BIG", 40.0, opened, "신호", 50.0)]
        return []
    asks = {"PEN": 1.00, "UP": 0.60, "BIG": 40.5}
    book = lambda sym: SimpleNamespace(has_quote=True, ask=asks[sym])
    mv = SimpleNamespace(q=q, _asof=lambda: now.isoformat(), book=book)
    ctx = SimpleNamespace(now=now, trade_date=date(2026, 11, 27), session="REGULAR", held=set(), mv=mv)
    s = DeepLimit({"entry_ttl_seconds": 180, "hold_hours": 2, "take_profit_pct": 30.0, "stop_loss_pct": 10.0,
                   "min_price": 0.01, "max_price": 15.0, "max_chase_pct": 10.0})
    plans = s.scan(ctx)
    assert "strat='D1'" in seen["sql"] and "status='OPEN'" in seen["sql"]
    assert [p.symbol for p in plans] == ["PEN"]                            # UP 은 신호가보다 20% 올라 있고, BIG 은 가격 상한 밖
    p = plans[0]
    assert abs(p.price - 1.00) < 1e-9 and abs(p.stop - 0.90) < 1e-9 and abs(p.target - 1.30) < 1e-9
    assert p.deadline == datetime.fromisoformat(opened) + timedelta(seconds=180, hours=2)
