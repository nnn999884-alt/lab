from datetime import date, datetime, timedelta

from pennybot.sessions import ET

D = date(2026, 10, 21)


def et(h, m, d=D):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET)


def test_breakout_mimic_scan_reads_b1_signals_not_a1(env):
    """B1 은 A1 과 별도 strat 행만 읽는다 — 엄연히 다른 전략이라 섞이면 안 된다."""
    from pennybot.trading.breakoutmimic import BreakoutMimic
    from pennybot.trading.strategies import Ctx

    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(5, 0)
    opened = (clock[0] - timedelta(seconds=10)).isoformat()
    mv.q = lambda sql, args=(): [("PEN", 1.0, opened, "고점 돌파 신호가 1.05 → −5% 지정가 3분", 1.05)] if "B1" in sql else []
    tr.tcfg.strategies["breakout_mimic"]["sessions"] = ["DAY", "PRE", "REGULAR", "AFTER"]
    plans = BreakoutMimic(tr.tcfg.strategies["breakout_mimic"]).scan(Ctx(clock[0], D, "PRE", tr.cal, mv, tr.tcfg))
    assert len(plans) == 1
    p = plans[0]
    assert p.strategy == "breakout_mimic" and p.symbol == "PEN" and p.price == 1.0
    assert round(p.target, 4) == round(1.0 * 1.30, 4)
    assert round(p.stop, 4) == round(1.0 * 0.70, 4)
    assert p.deadline == datetime.fromisoformat(opened) + timedelta(seconds=180, hours=2)


def test_breakout_mimic_is_not_swing_deadline_forces_exit(env):
    """B1 은 A1·D1·M1(SWING) 과 달리 보유 기한이 지나면 그대로 강제 청산한다 — 그 봇 실제 규칙 그대로(2시간)."""
    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(10, 0)
    dl = clock[0] - timedelta(hours=1)
    t = {"id": 1, "symbol": "PEN", "strategy": "breakout_mimic", "remaining": 10, "qty": 10, "entry_price": 1.00,
         "high_water": 1.02, "deadline": dl.isoformat(), "sell_from": dl.isoformat(), "stop": 0.7, "target": 1.3,
         "trade_date": D.isoformat(), "entry_ts": (dl - timedelta(hours=5)).isoformat(), "scaled": 0, "trail_pct": 0}
    reason = tr._exit_reason(t, 1.00, clock[0], "REGULAR")
    assert reason is not None and reason[0] == "강제 청산 시각"
