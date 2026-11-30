from datetime import date, datetime, timedelta

import pytest

from pennybot.config import TradingConfig
from pennybot.sessions import ET, SessionCalendar
from pennybot.trading import Control, Journal, PaperExchange, Trader
from pennybot.trading.exchange import Book
from pennybot.trading.risk import Account, Risk

D = date(2026, 10, 21)
PREV = date(2026, 10, 20)


def et(h, m, d=D):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ET)


def test_midday_entry_block_records_rejected_signal_without_crashing(env):
    from pennybot.trading.strategies import Plan

    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(13, 30)

    class Candidate:
        KEEP_OVERNIGHT = False
        SESSIONS = {"REGULAR"}
        p = {}

        def scan(self, ctx):
            return [Plan("scalp", "PEN", True, "candidate", score=5, price=1.0)]

    tr.strategies = {"scalp": Candidate()}
    tr.scan_and_enter(clock[0], D, "REGULAR")
    signals = journal.q("SELECT ok, reason FROM signals WHERE symbol='PEN'")
    assert len(signals) == 1
    assert signals[0]["ok"] == 0 and "13:00~15:00 ET" in signals[0]["reason"]
    assert journal.open_trades() == []


def test_alert_limit_signal_reaches_paper_order_journal(env):
    from pennybot.trading.alertlimit import AlertLimit

    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(5, 0)
    market.set("PEN", 1.04, 1.06)
    tr.tcfg.strategies["alert_limit"]["enabled"] = True
    tr.tcfg.strategies["alert_limit"]["sessions"] = ["DAY", "PRE", "REGULAR", "AFTER"]
    tr.tcfg.strategies["alert_limit"]["min_price"] = 0.01
    tr.strategies = {"alert_limit": AlertLimit(tr.tcfg.strategies["alert_limit"])}
    opened = (clock[0] - timedelta(seconds=10)).isoformat()
    mv.q = lambda sql, args=(): [("PEN", 1.0, opened, "알림가 1.05", 1.05)]
    tr.scan_and_enter(clock[0], D, "PRE")
    trades = journal.q("SELECT id, strategy, status FROM trades WHERE strategy='alert_limit'")
    assert len(trades) == 1
    assert journal.q("SELECT trade_id, side, status FROM orders WHERE trade_id=?", (trades[0]["id"],))


def test_a1_has_no_position_count_cap_but_keeps_per_trade_budget(env):
    tr, market, mv, clock, journal, ctl, ex = env
    tr.tcfg.max_open_positions = 0
    tr.tcfg.strategies["alert_limit"]["max_positions"] = 0
    tr.tcfg.strategies["alert_limit"]["enabled"] = True
    tr.tcfg.strategies["alert_limit"]["sessions"] = ["DAY", "PRE", "REGULAR", "AFTER"]
    active = [{"strategy": "alert_limit", "symbol": f"OLD{i}"} for i in range(5)]
    assert tr.risk.can_enter("alert_limit", "NEW", D.isoformat(), active,
                             now=clock[0], acct=Account(1000, 1000)) is None
    p = tr.tcfg.strategies["alert_limit"]
    assert p["sizing_slots"] == 3
    assert tr.risk.size("alert_limit", 1.0, 0.7, Account(1000, 1000)) > 0


def test_runtime_position_and_cash_limits_apply_to_new_entries(env):
    tr, market, mv, clock, journal, ctl, ex = env
    tr.tcfg.strategies["alert_limit"]["enabled"] = True
    tr.tcfg.strategies["alert_limit"]["sessions"] = ["DAY", "PRE", "REGULAR", "AFTER"]
    ctl.update(limits={"max_open_positions": 2,
                       "strategy_max_positions": {"alert_limit": 1, "model_pick": 2},
                       "cash_per_trade_pct": 20.0, "max_position_pct": 30.0,
                       "max_position_usd": 500.0, "risk_per_trade_pct": 10.0})
    active = [{"strategy": "alert_limit", "symbol": "OLD"}]
    assert tr.risk.can_enter("alert_limit", "NEW", D.isoformat(), active,
                             now=clock[0], acct=Account(1000, 1000)) == "전략 동시 보유 한도"
    active.append({"strategy": "model_pick", "symbol": "OTHER"})
    assert tr.risk.can_enter("alert_limit", "NEW", D.isoformat(), active,
                             now=clock[0], acct=Account(1000, 1000)) == "전체 동시 보유 한도"
    assert tr.risk.size("alert_limit", 2.0, 1.4, Account(1000, 1000)) == 100
    ctl.update(limits={"cash_per_trade_pct": 5.0})
    assert tr.risk.size("alert_limit", 2.0, 1.4, Account(1000, 1000)) == 25
    ctl.update(limits={"cash_per_trade_pct": None})
    assert tr.risk.size("alert_limit", 2.0, 1.4, Account(1000, 1000)) == 16


def test_a1_price_range_extends_to_15(env):
    from pennybot.trading.alertlimit import AlertLimit
    from pennybot.trading.strategies import Ctx

    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(5, 0)
    tr.cal.refresh(clock[0])
    opened = (clock[0] - timedelta(seconds=10)).isoformat()
    mv.q = lambda sql, args=(): [("IN", 15.0, opened, "signal", 15.0),
                                 ("OUT", 15.01, opened, "signal", 15.01)]
    tr.tcfg.strategies["alert_limit"]["sessions"] = ["DAY", "PRE", "REGULAR", "AFTER"]
    tr.tcfg.strategies["alert_limit"]["hold_until_session_end"] = []
    plans = AlertLimit(tr.tcfg.strategies["alert_limit"]).scan(
        Ctx(clock[0], D, "PRE", tr.cal, mv, tr.tcfg))
    assert [p.symbol for p in plans] == ["IN"]
    assert plans[0].deadline == datetime.fromisoformat(opened) + timedelta(seconds=180, hours=5)


@pytest.mark.parametrize("kind,bid,ask,order_type", [
    ("early20", 0.995, 1.005, "MARKET"),
    ("reaccel", 0.995, 1.005, "MARKET"),
    ("burst", 0.995, 1.005, "LIMIT"),
    ("early20", 0.95, 1.005, "LIMIT"),
    ("early20", 1.02, 1.04, "LIMIT"),
])
def test_a1_routes_only_strong_alerts_with_safe_quotes_to_market(env, kind, bid, ask, order_type):
    from pennybot.alertperf import LABELS
    from pennybot.trading.alertlimit import AlertLimit

    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(5, 0)
    market.set("PEN", bid, ask)
    tr.tcfg.strategies["alert_limit"]["enabled"] = True
    tr.tcfg.strategies["alert_limit"]["sessions"] = ["DAY", "PRE", "REGULAR", "AFTER"]
    tr.strategies = {"alert_limit": AlertLimit(tr.tcfg.strategies["alert_limit"])}
    opened = (clock[0] - timedelta(seconds=10)).isoformat()
    mv.q = lambda sql, args=(): [("PEN", 0.97, opened, LABELS[kind], 1.0)]

    tr.scan_and_enter(clock[0], D, "PRE")
    orders = journal.q("SELECT o.type, o.price FROM orders o JOIN trades t ON t.id=o.trade_id "
                       "WHERE t.strategy='alert_limit'")
    assert len(orders) == 1
    assert orders[0]["type"] == order_type
    if order_type == "LIMIT":
        assert orders[0]["price"] == pytest.approx(0.97)


def test_m1_signal_reaches_paper_order_journal(env):
    from pennybot.trading.modelpick import ModelPick

    tr, market, mv, clock, journal, ctl, ex = env
    clock[0] = et(22, 0, PREV)
    tr.cal.refresh(clock[0])
    market.set("PEN", 1.00, 1.01)
    tr.tcfg.strategies["model_pick"]["enabled"] = True
    tr.strategies = {"model_pick": ModelPick(tr.tcfg.strategies["model_pick"])}
    tr.strategies["model_pick"].journal = journal
    opened = (clock[0] - timedelta(seconds=10)).isoformat()
    mv.q = lambda sql, args=(): [("PEN", 1.0, opened, "M1 model pick", 85)]
    tr.scan_and_enter(clock[0], D, "DAY")
    trades = journal.q("SELECT id, strategy, status, deadline FROM trades WHERE strategy='model_pick'")
    assert len(trades) == 1, journal.q("SELECT strategy, reason FROM signals WHERE strategy='model_pick'")
    assert journal.q("SELECT trade_id, side FROM orders WHERE trade_id=?", (trades[0]["id"],))
    assert datetime.fromisoformat(trades[0]["deadline"]) == clock[0] + timedelta(hours=5)
    tr.scan_and_enter(clock[0], D, "DAY")
    assert len(journal.q("SELECT id FROM trades WHERE strategy='model_pick'")) == 1


@pytest.mark.parametrize("strategy_name", ["alert_limit", "model_pick"])
def test_signal_bridges_never_submit_in_live_mode(env, strategy_name):
    tr, market, mv, clock, journal, ctl, ex = env
    from pennybot.trading.alertlimit import AlertLimit
    from pennybot.trading.modelpick import ModelPick
    tr.strategies = {strategy_name: {"alert_limit": AlertLimit, "model_pick": ModelPick}[strategy_name](
        tr.tcfg.strategies[strategy_name])}
    tr.tcfg.strategies[strategy_name]["enabled"] = True
    journal.mode = "live"
    clock[0] = et(22, 0, PREV)
    tr.cal.refresh(clock[0])
    market.set("PEN", 1.0, 1.01)
    mv.q = lambda sql, args=(): [("PEN", 1.0, (clock[0] - timedelta(seconds=10)).isoformat(), "signal", 90)]
    tr.scan_and_enter(clock[0], D, "DAY")
    assert journal.q("SELECT id FROM trades") == []


def test_repeated_rejections_are_throttled_but_reason_changes_are_logged(tmp_path):
    journal = Journal(tmp_path / "signals.db")
    row = {"ts": et(5, 0).isoformat(), "trade_date": D.isoformat(), "session": "PRE",
           "strategy": "runner_overnight", "symbol": "PEN", "ok": 0,
           "reason": "no quote", "score": 0, "price": 1.0}
    journal.log_signals([row])
    journal.log_signals([{**row, "ts": et(5, 1).isoformat()}])
    journal.log_signals([{**row, "ts": et(5, 1).isoformat(), "reason": "low volume"}])
    journal.log_signals([{**row, "ts": et(5, 6).isoformat()}])
    assert [r["reason"] for r in journal.q("SELECT reason FROM signals ORDER BY ts, rowid")] == [
        "no quote", "low volume", "no quote"]


class FakeMarket:
    def __init__(self):
        self.books = {}

    def set(self, sym, bid, ask, size=10_000, last=None):
        self.books[sym] = Book(sym, bid, ask, size, size, last or (bid + ask) / 2)

    def book(self, sym):
        return self.books.get(sym, Book(sym, 0, 0, 0, 0, 0))


class FakeMV:
    def __init__(self, market):
        self.m = market
        # 전날 +45% 급등, 고가권 마감, 거래량 400만 주
        self.run = [{"symbol": "PEN", "prev_close": 0.70, "close": 1.02, "change_pct": 45.7,
                     "volume": 4_000_000, "close_loc": 0.85}]
        self.closes = {"PEN": 1.02, "IWM": 200.0, "DIP": 2.00}
        self.filings = []
        self.recent = {}
        self.latest = {}
        self.path = []
        self.hot = []
        self.shorts = {}
        self.names = {}
        self.day_dollar = {}
        self.flow = []
        self.bars = []                            # bars_1m 대역: 최신 → 과거 [(open, close, volume)]
        self.ohlc = None                          # (open, high, low, close, volume) 대역 (클라이맥스 테스트용)

    def prev_trade_date(self, d): return PREV
    def runners(self, d, min_pct=30.0): return self.run
    def toss_hot(self, d): return self.hot
    def prev_close(self, sym, d, allow_api=True): return self.closes.get(sym)
    def ret_5d(self, sym, d): return 0.1
    def filings_for(self, sym, days, now): return self.recent.get(sym, [])
    def filings_since(self, since): return self.filings
    def latest_prices(self, d, session): return self.latest
    def session_path(self, sym, d, session): return [(str(i), p) for i, p in enumerate(self.path)]
    def book(self, sym): return self.m.book(sym)
    def short_ratio(self, sym, d): return self.shorts.get(sym, (None, None))
    def name(self, sym): return self.names.get(sym)
    def day_stats(self, sym, max_age=120): return {"dollar": self.day_dollar[sym]} if sym in self.day_dollar else {}
    def recent_flow(self, since, kinds=("burst", "after_move", "bottom_bounce", "early20", "steady")):
        return [e for e in self.flow if e["kind"] in kinds]
    def _asof(self): return "9999"
    def q(self, sql, args):                       # bars_1m: 최신 → 과거 [(open, close, volume)]
        if "high" in sql and "low" in sql:
            return self.ohlc[:66] if self.ohlc is not None else []
        if "open" in sql:
            return self.bars[:66]
        return [(r[2],) for r in self.bars[:21]]


class FakeProfile:
    def __init__(self, score, reasons=(), positive=()):
        self.score, self.reasons, self.recent_positive = score, list(reasons), list(positive)


class FakeFund:
    def __init__(self):
        self.scores = {}
        self.flag_map = {}
        self.share_map = {"PEN": 5_000_000}

    def profile(self, sym, price, d): return FakeProfile(self.scores.get(sym, 20))
    def flags(self, sym, d, has_catalyst): return self.flag_map.get(sym, [])
    def shares(self, sym, d): return self.share_map.get(sym)


@pytest.fixture
def env(tmp_path):
    market = FakeMarket()
    market.set("IWM", 199.9, 200.1)
    clock = [et(1, 0)]                       # 데이마켓 (한국 14:00)
    tcfg = TradingConfig(paper_cash=10_000)
    tcfg.stop_loss_pct_override = 0.0      # 전략별 손절폭을 검증하는 테스트라 전역 −50% 덮어쓰기는 끈다
    tcfg.strategies["dilution_catalyst"]["enabled"] = False
    tcfg.strategies["day_ignition"]["enabled"] = False
    # 11/19 전략 7개 조건표로 기본값이 바뀌었다 — 이 파일의 테스트는 예전 숫자를 전제로 하니 예전 값으로 고정해서 돌린다
    for _n, _legacy in {"runner_overnight": dict(take_profit_pct=12.0, stop_loss_pct=10.0, scale_out_pct=0.5, trail_pct=8.0),
                        "scalp": dict(take_profit_pct=8.0, stop_loss_pct=6.0, max_hold_minutes=120, take_profit_pct_override=10.0,
                                      scale_out_pct=0.5, trail_pct=2.0)}.items():
        tcfg.strategies[_n].update(_legacy)
        tcfg.strategies[_n].pop("stop_loss_pct_override", None)
        tcfg.strategies[_n].pop("max_spread_pct", None)
    tcfg.strategies["steady_trend"]["enabled"] = True
    tcfg.strategies["regular_momentum"]["enabled"] = True
    tcfg.hard_filter_strategies = []                        # 공통 하드 필터는 따로 테스트 (tests/test_rules7.py)
    tcfg.strategies["runner_overnight"]["enabled"] = True       # 기본 꺼짐이지만 테스트는 켜고 돌림
    tcfg.strategies["runner_overnight"]["entry_discount_pct"] = 0.0   # 아래 테스트는 즉시 체결을 가정 (할인은 따로 테스트)
    ex = PaperExchange(market, 10_000, tmp_path / "paper.json")
    j = Journal(tmp_path / "t.db")
    ctl = Control(tmp_path)
    mv = FakeMV(market)
    fund = FakeFund()
    tr = Trader(ex, j, SessionCalendar(), mv, tcfg, ctl, clock=lambda: clock[0], fund=fund)
    tr.fake_fund = fund
    return tr, market, mv, clock, j, ctl, ex


def test_runner_overnight_skips_high_short_ratio(env):
    """공매도 비율이 전략 설정(max_short_ratio) 이상이면 오버나이트 진입을 거른다."""
    tr, market, mv, clock, j, ctl, ex = env
    mv.shorts["PEN"] = (0.6, 0.5)      # 60% (설정 기본값 50% 이상)
    tr.tcfg.strategies["runner_overnight"]["max_spread_pct"] = 0.0   # 점수 조건 2개 중 1개: 스프레드도 안 맞게
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    assert j.q("SELECT * FROM trades") == []


def test_runner_overnight_skips_short_surge(env):
    """공매도 비율 자체는 낮아도 평소(5일 평균) 대비 급증했으면 거른다."""
    tr, market, mv, clock, j, ctl, ex = env
    mv.shorts["PEN"] = (0.3, 0.1)      # 평소 10% → 오늘 30% (3배 급증, 설정 기본값 1.5배 이상)
    tr.tcfg.strategies["runner_overnight"]["max_spread_pct"] = 0.0   # 점수 조건 2개 중 1개: 스프레드도 안 맞게
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    assert j.q("SELECT * FROM trades") == []


def test_dilution_score_no_longer_blocks_entry(env):
    """희석 점수 자체로는 더는 안 거른다 (RENT 사례: 100점이어도 +32% 지속) — 참고 정보로만 note 에 남는다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.fake_fund.scores["PEN"] = 100          # 예전 상한(45)보다 훨씬 높아도 이제는 안 막힘
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"


def test_full_cycle_day_buy_premarket_sell(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "OPEN" and t["entry_session"] == "DAY" and t["qty"] > 0
    # 수량: 최악의 갭 35% 기준 손실 ≤ 계좌 1%($100) → 100 / (1.035×0.35) ≈ 276주
    assert t["qty"] == int(100 // (1.035 * 0.35))
    # 프리마켓 초반: 아직 매도 구간 전, 손절·익절도 아님 → 유지
    clock[0] = et(6, 0)
    market.set("PEN", 1.05, 1.06)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"
    # 개장 30분 전(09:00 ET)부터 매도 구간 → bid 에 매도
    clock[0] = et(9, 1)
    market.set("PEN", 1.07, 1.08)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "매도 구간" and t["exit_session"] == "PRE"
    assert t["pnl"] > 0
    assert j.q("SELECT COUNT(*) AS n FROM signals")[0]["n"] >= 1


def test_entry_discount_needs_price_pullback_to_fill(env):
    """entry_discount_pct=3: 신호 가격보다 3% 낮게 지정가를 걸고, 그 가격까지 안 내려오면 안 붙는다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["runner_overnight"]["entry_discount_pct"] = 3.0
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    o = j.q("SELECT price FROM orders WHERE purpose='entry'")[0]
    assert o["price"] == pytest.approx(1.035 * 0.97, rel=1e-6)
    assert j.q("SELECT status FROM trades")[0]["status"] == "PENDING"   # 3% 안 내려와서 아직 미체결
    market.set("PEN", 1.00, 1.003)            # ask(1.003) 가 지정가(1.035*0.97≈1.00395) 아래로 내려옴
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"


def test_spread_cap_varies_by_session():
    tcfg = TradingConfig()
    assert tcfg.spread_cap("REGULAR") < tcfg.spread_cap("PRE") < tcfg.spread_cap("AFTER") < tcfg.spread_cap("DAY")
    assert tcfg.spread_cap("CLOSED") == tcfg.max_spread_pct          # 세션별 설정에 없으면 기본값


def test_default_hard_stop_is_50pct():
    assert TradingConfig().stop_loss_pct_override == 50.0


def test_scan_keeps_running_outside_day_but_does_not_buy(env):
    """매수는 데이마켓에서만 하지만, 스캔 자체(후보 평가·사유 기록)는 다른 세션에서도 계속 돈다 —
    '지금 봇이 보는 것'이 데이마켓 끝났다고 멈추면 안 된다."""
    tr, market, mv, clock, j, ctl, ex = env
    clock[0] = et(6, 0)                      # 프리마켓
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    assert j.q("SELECT * FROM trades") == []                       # 매수는 안 함
    s = j.q("SELECT ok, reason FROM signals WHERE symbol='PEN' ORDER BY ts DESC LIMIT 1")[0]
    assert s["ok"] == 0 and "매수 시간 아님" in s["reason"] and "프리마켓" in s["reason"]


def test_scalp_buys_on_realtime_flow_signal_outside_day_session(env):
    """scalp 는 실시간 수급 신호(거래 터짐 등)가 뜨면 세션 상관없이 바로 사지만, runner_overnight 같은
    데이마켓 전용 전략은 같은 세션에서 조건이 맞아도 '매수 시간 아님'으로 막혀야 한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0
    clock[0] = et(17, 0)                       # 애프터마켓
    market.set("PEN", 1.03, 1.035)             # runner_overnight 조건은 맞지만 세션 때문에 막혀야 함
    market.set("FLO", 2.00, 2.02)
    mv.flow = [{"symbol": "FLO", "kind": "burst", "ts": "x", "text": "거래 터짐 +12%", "chg": 12.0}]
    tr.tick()
    rows = {r["symbol"]: r["status"] for r in j.q("SELECT symbol, status FROM trades")}
    assert rows.get("FLO") == "OPEN"
    assert "PEN" not in rows
    s = j.q("SELECT ok, reason FROM signals WHERE symbol='PEN' ORDER BY ts DESC LIMIT 1")[0]
    assert s["ok"] == 0 and "매수 시간 아님" in s["reason"] and "애프터마켓" in s["reason"]


def test_scalp_ignores_symbol_already_held(env):
    """같은 종목을 이미 들고 있으면 scalp 가 또 신호를 중복으로 사지 않는다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0
    clock[0] = et(1, 0)
    market.set("PEN", 1.03, 1.035)
    tr.tick()                                   # runner_overnight 로 PEN 진입
    assert j.q("SELECT status FROM trades WHERE symbol='PEN'")[0]["status"] == "OPEN"
    mv.flow = [{"symbol": "PEN", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 5.0}]
    tr.tick()
    assert j.q("SELECT COUNT(*) AS n FROM trades WHERE symbol='PEN'")[0]["n"] == 1


def test_scalp_does_not_sell_immediately_after_buy(env):
    """sell_from 을 '지금'으로 두면 '매도 구간' 체크가 사자마자 바로 먹혀서 들고 있지도 못하고 팔리는 버그가 있었다 —
    목표가·손절가 어느 쪽도 안 건드렸으면 그 다음 틱에도 그대로 들고 있어야 한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0
    clock[0] = et(17, 0)
    market.set("FLO", 2.00, 2.02)
    mv.flow = [{"symbol": "FLO", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 12.0}]
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"
    mv.flow = []
    market.set("FLO", 2.00, 2.02)                # 목표가·손절가 둘 다 안 건드림
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_stale_exit_after_hours_of_no_movement_outside_day_session(env):
    """데이마켓이 아닌 세션에서 3시간 동안 가격이 거의 안 움직이면 '변동없음'으로 정리한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0
    tr.tcfg.strategies["scalp"]["max_hold_minutes"] = 300   # 강제 청산 시각이 끼어들지 않게 충분히 길게
    clock[0] = et(10, 0)                         # 정규장
    market.set("FLO", 2.00, 2.02)
    mv.flow = [{"symbol": "FLO", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 12.0}]
    tr.tick()                                     # 매수 체결
    tr.tick()                                     # 같은 틱에선 아직 PENDING이라 '변동없음' 기준가가 이 틱에서 잡힌다
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"
    clock[0] = et(12, 59)                        # 거의 3시간, 가격도 거의 그대로 → 아직
    market.set("FLO", 2.01, 2.02)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"
    clock[0] = et(13, 1)                         # 3시간 지남
    tr.tick()
    t = j.q("SELECT status, exit_reason FROM trades WHERE symbol='FLO'")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "변동없음 청산"


def test_stale_exit_does_not_apply_during_day_session(env):
    """데이마켓은 원래 몇 시간씩 조용하다가 프리마켓에서 움직이는 구조(오버나이트 전략의 전제)라,
    데이마켓에서 조용한 건 '변동없음'으로 치면 안 된다."""
    tr, market, mv, clock, j, ctl, ex = env
    clock[0] = et(1, 0)
    market.set("PEN", 1.03, 1.035)
    tr.tick()                                     # runner_overnight: 데이마켓에 진입
    clock[0] = et(4, 10)                          # 3시간 넘게 지났지만 가격은 그대로, 세션은 아직 DAY 끝물(04:00 전)
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"


def _dump_bars(vol=5000.0, price=1.0, red=True):
    """최근 5분: 거래량·거래대금이 함께 터진 음봉 / 앞 60분: 평소."""
    head = [(price, price - 0.01 if red else price, vol) for _ in range(5)]
    tail = [(1.0, 1.0, 1000) for _ in range(61)]
    return head + tail


def _thin_bars():
    """최근 5분: 거래량·거래대금이 마른 음봉 (매집)."""
    head = [(1.0, 0.995, 200) for _ in range(5)]
    tail = [(1.0, 1.0, 1000) for _ in range(61)]
    return head + tail


def _flo_entry(tr, market, mv, clock, j):
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0
    tr.tcfg.strategies["scalp"]["max_hold_minutes"] = 600
    tr.tcfg.strategies["scalp"]["stop_loss_pct"] = 50.0
    clock[0] = et(10, 0)
    market.set("FLO", 2.00, 2.02)
    mv.flow = [{"symbol": "FLO", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 12.0}]
    tr.tick()
    tr.tick()
    mv.flow = []
    clock[0] = et(10, 30)
    market.set("FLO", 2.07, 2.09)
    tr.tick()


def test_decline_with_thin_volume_is_accumulation_and_holds(env):
    """거래량·거래대금이 마른 하락은 매집 — 들고 간다.

    2026-10-28~30 실기록: '수급 없는 하락'으로 잘라낸 9건 모두 청산 직후 반등 (1시간 평균 +10.9%),
    그중 거래량·대금이 함께 터진 음봉은 0건이었다."""
    tr, market, mv, clock, j, ctl, ex = env
    _flo_entry(tr, market, mv, clock, j)
    mv.bars = _thin_bars()
    clock[0] = et(14, 5)
    market.set("FLO", 1.95, 1.97)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_decline_exit_fires_on_volume_and_dollar_dump(env):
    """거래량과 거래대금이 함께 터진 음봉(물량 던지기)이면 청산."""
    tr, market, mv, clock, j, ctl, ex = env
    _flo_entry(tr, market, mv, clock, j)
    mv.bars = _dump_bars()
    clock[0] = et(14, 5)
    market.set("FLO", 1.95, 1.97)
    tr.tick()
    t = j.q("SELECT status, exit_reason FROM trades WHERE symbol='FLO'")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "물량 던지기 청산"


def test_decline_ignores_volume_without_dollar_volume(env):
    """주식 수만 터지고 거래대금이 안 늘면(싼 가격에 물량만 많은 경우) 던지기로 보지 않는다."""
    tr, market, mv, clock, j, ctl, ex = env
    _flo_entry(tr, market, mv, clock, j)
    mv.bars = [(1.0, 0.99, 5000), (1.0, 1.0, 1000)] * 33      # 거래량 5배, 거래대금 그대로
    clock[0] = et(14, 5)
    market.set("FLO", 1.95, 1.97)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_decline_exit_ignores_sideways_drift_near_the_high(env):
    """고점 아래에서 조금 횡보하는 것(낙폭 < dump_min_dd_pct)은 하락이 아니다 (XNDU 2026-10-28)."""
    tr, market, mv, clock, j, ctl, ex = env
    _flo_entry(tr, market, mv, clock, j)
    mv.bars = _dump_bars()
    clock[0] = et(14, 5)
    market.set("FLO", 2.04, 2.06)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def _climax_bars(close, high, vol=50_000.0):
    """최근 1분 (open, high, low, close, volume) + 앞 30분 평소 거래량."""
    head = [(2.10, high, 2.05, close, vol)]
    tail = [(2.00, 2.01, 1.99, 2.00, 1_000.0) for _ in range(30)]
    return head + tail


def _set_climax(mv, close, high, vol=50_000.0):
    mv.ohlc = _climax_bars(close, high, vol)
    mv.bars = [(2.10, close, vol)] + [(2.00, 2.00, 1_000.0)] * 30


def _climax_setup(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["take_profit_pct_override"] = 50.0
    _flo_entry(tr, market, mv, clock, j)
    clock[0] = et(10, 5)
    return tr, market, mv, clock, j


def test_volume_climax_holds_when_volume_spikes_into_a_strong_close(env):
    """거래량만 터지고 고가권에 마감한 상승은 클라이맥스가 아니다 (2026-10-31 조기 청산 사례)."""
    tr, market, mv, clock, j = _climax_setup(env)
    _set_climax(mv, close=2.24, high=2.25)
    market.set("FLO", 2.24, 2.26)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_volume_climax_exits_on_blowoff_bar_with_long_upper_wick(env):
    """+10% 이상 오른 뒤 거래량이 터지고 윗꼬리가 길면 매수 클라이맥스로 보고 판다."""
    tr, market, mv, clock, j = _climax_setup(env)
    _set_climax(mv, close=2.12, high=2.40)
    market.set("FLO", 2.24, 2.26)
    tr.tick()
    t = j.q("SELECT status, exit_reason FROM trades WHERE symbol='FLO'")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "거래량 클라이맥스"


def test_volume_climax_needs_five_times_the_average_volume(env):
    """거래량이 평소의 5배에 못 미치면 윗꼬리가 길어도 팔지 않는다."""
    tr, market, mv, clock, j = _climax_setup(env)
    _set_climax(mv, close=2.12, high=2.40, vol=2_000.0)
    market.set("FLO", 2.24, 2.26)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_volume_climax_needs_ten_percent_gain(env):
    """+10%에 못 미친 상승은 클라이맥스로 보지 않는다."""
    tr, market, mv, clock, j = _climax_setup(env)
    _set_climax(mv, close=2.12, high=2.40)
    market.set("FLO", 2.14, 2.16)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_decline_exit_waits_when_money_is_flowing_in(env):
    """거래량·대금이 터져도 최근 60분 매집·거래터짐 신호가 붙어 있으면 다시 지켜본다."""
    tr, market, mv, clock, j, ctl, ex = env
    _flo_entry(tr, market, mv, clock, j)
    mv.bars = _dump_bars()
    mv.flow = [{"symbol": "FLO", "kind": "steady", "ts": "x", "text": "꾸준히 거래 붙음", "chg": 1.0}]
    clock[0] = et(14, 5)
    market.set("FLO", 1.97, 1.99)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_morning_cutoff_flattens_positions_regardless_of_strategy_deadline(env):
    """전략 자체 강제 청산 시각이 9시(ET)보다 늦게 잡혀 있어도, 9시가 되면 전략 상관없이 정리한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0
    tr.tcfg.strategies["scalp"]["max_hold_minutes"] = 120
    clock[0] = et(7, 50)                          # 프리마켓, scalp 강제청산(09:50)은 9시보다 늦게 잡힘
    market.set("FLO", 2.00, 2.02)
    mv.flow = [{"symbol": "FLO", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 12.0}]
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"
    clock[0] = et(8, 59)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"
    clock[0] = et(9, 1)
    tr.tick()
    t = j.q("SELECT status, exit_reason FROM trades WHERE symbol='FLO'")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "장 마감 전 정리"


def test_deadline_extends_only_while_still_rising(env):
    """강제 청산 시각에 아직 오르는 중이면 안 팔고, 추세가 꺾이거나 기한 뒤 4시간이 지나면 판다 (단타 전략만 — SWING 전략은 보유 기한 강제청산 자체가 없음, test_swing_strategy_has_no_deadline_exit 참고)."""
    tr, market, mv, clock, j, ctl, ex = env
    clock[0] = et(10, 0)
    dl = clock[0] - timedelta(minutes=1)
    t = {"id": 1, "symbol": "PEN", "strategy": "scalp", "remaining": 10, "qty": 10, "entry_price": 1.00,
         "high_water": 1.10, "deadline": dl.isoformat(), "sell_from": dl.isoformat(), "stop": 0.7, "target": 1.3,
         "trade_date": D.isoformat(), "entry_ts": (dl - timedelta(hours=5)).isoformat(), "scaled": 0, "trail_pct": 0}
    rows_up = [(1.10,)] + [(1.05,)] * 9 + [(1.00,)]           # 10분 전 종가 1.00 → 지금 1.09 로 상승
    mv.q = lambda sql, args=(): rows_up
    mv._asof = lambda: clock[0].isoformat()
    assert tr._deadline_extend(t, 1.09, clock[0]) is True
    assert tr._exit_reason(t, 1.09, clock[0], "REGULAR") is None             # 기한이 지났어도 안 판다
    assert tr._deadline_extend(t, 1.05, clock[0]) is False                    # 고점 1.10 에서 3% 넘게 밀림
    assert tr._exit_reason(t, 1.05, clock[0], "REGULAR")[0] == "강제 청산 시각"
    assert tr._deadline_extend(t, 0.99, clock[0]) is False                    # 진입가 아래
    mv.q = lambda sql, args=(): [(1.10,)] + [(1.20,)] * 9 + [(1.20,)]         # 10분 전보다 낮음 = 꺾임
    assert tr._deadline_extend(t, 1.09, clock[0]) is False
    mv.q = lambda sql, args=(): rows_up
    assert tr._deadline_extend(t, 1.09, dl + timedelta(hours=4, minutes=1)) is False   # 최대 연장 4시간


def test_alert_limit_trails_from_high_after_gain(env):
    """A1·D1: 고점이 진입가 +5% 를 넘은 뒤 고점 대비 −5% 밀리면 익절 (수익 지키기). +10% 못 간 건 건드리지 않는다."""
    tr, market, mv, clock, j, ctl, ex = env
    clock[0] = et(10, 0)
    dl = clock[0] + timedelta(hours=1)
    t = {"id": 1, "symbol": "PEN", "strategy": "alert_limit", "remaining": 10, "qty": 10, "entry_price": 1.00,
         "high_water": 1.20, "deadline": dl.isoformat(), "sell_from": dl.isoformat(), "stop": 0.7, "target": 1.3,
         "trade_date": D.isoformat(), "entry_ts": (clock[0] - timedelta(minutes=30)).isoformat(), "scaled": 0, "trail_pct": 0}
    r = tr._exit_reason(t, 1.12, clock[0], "REGULAR")           # 고점 1.20 에서 −6.7%
    assert r and "고점 대비 −5% 익절" in r[0]
    assert tr._exit_reason(t, 1.16, clock[0], "REGULAR") is None   # −3.3% 는 아직
    t["high_water"] = 1.04                                         # +4% 까지만 갔다 → 트레일링 미작동
    assert tr._exit_reason(t, 0.99, clock[0], "REGULAR") is None


def test_swing_strategy_has_no_deadline_exit(env):
    """M1·A1·D1(SWING)은 hold_hours 기한이 지나도 강제 청산하지 않는다 — 손절·익절·고점 대비 트레일링으로만 정리 (2026-11-30)."""
    tr, market, mv, clock, j, ctl, ex = env
    clock[0] = et(10, 0)
    dl = clock[0] - timedelta(hours=10)                            # 기한이 한참 지난 상태
    t = {"id": 1, "symbol": "PEN", "strategy": "alert_limit", "remaining": 10, "qty": 10, "entry_price": 1.00,
         "high_water": 1.02, "deadline": dl.isoformat(), "sell_from": dl.isoformat(), "stop": 0.7, "target": 1.3,
         "trade_date": D.isoformat(), "entry_ts": (dl - timedelta(hours=5)).isoformat(), "scaled": 0, "trail_pct": 0}
    # 고점에서 거의 안 밀렸고 손절·익절도 안 걸림 — 기한만 지난 상태인데도 강제 청산 사유가 나오면 안 된다
    assert tr._exit_reason(t, 1.00, clock[0], "REGULAR") is None


def test_stop_loss_suppressed_near_session_transition(env):
    """세션 전환(장통합) 직후 몇 분은 호가가 순간적으로 튈 수 있어 그동안은 손절을 보류하고,
    그 구간이 지나면 정상적으로 손절한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.backstop = False   # 서버 손절 안전망은 봇 로직과 별개로 발동하므로, 봇 쪽 억제 효과를 보려면 꺼야 한다
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    clock[0] = et(4, 1)                           # DAY→PRE 전환(04:00) 1분 후 — 전환 버퍼(3분) 안
    market.set("PEN", 0.80, 0.82)                  # 손절가(−10%) 훨씬 아래
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"        # 전환 버퍼라 손절 보류
    clock[0] = et(4, 5)                            # 전환 버퍼 지남
    tr.tick()
    t = j.q("SELECT status, exit_reason FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "손절"


def test_steady_trend_buys_on_persistent_signal_and_rides_past_after_close(env):
    """steady_trend 은 scalp 과 달리 '매집'(steady) 신호에 반응하고, 애프터마켓이 끝난다고 거기서 끊지 않고
    다음 데이마켓 시작 직전까지 들고 간다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["scalp"]["enabled"] = False
    tr.tcfg.strategies["steady_trend"]["entry_discount_pct"] = 0.0
    clock[0] = et(17, 0)                               # 애프터마켓
    market.set("FLO", 2.00, 2.02)
    mv.flow = [{"symbol": "FLO", "kind": "steady", "ts": "x", "text": "꾸준히 거래 붙음", "chg": 6.0}]
    tr.tick()
    t = j.q("SELECT status, strategy, deadline FROM trades WHERE symbol='FLO'")[0]
    assert t["status"] == "OPEN" and t["strategy"] == "steady_trend"
    assert datetime.fromisoformat(t["deadline"]) == et(20, 0)   # 다음 데이마켓 시작 직전까지 (애프터마켓 끝이 아님)
    mv.flow = []
    clock[0] = et(19, 45)                              # 애프터마켓 거의 끝 — 목표가·손절가 안 걸렸으면 계속 보유
    market.set("FLO", 2.00, 2.02)
    tr.tick()
    assert j.q("SELECT status FROM trades WHERE symbol='FLO'")[0]["status"] == "OPEN"


def test_regular_momentum_buys_during_regular_session_on_flow_signal(env):
    """유일한 '장중 전용' 전략: 다른 전략들은 전부 데이마켓에만 사서 정규장 중엔 신규 매수를 안 하는데,
    regular_momentum 은 정규장 중에 실시간 수급 신호가 뜨면 그 자리에서 산다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["regular_momentum"]["entry_discount_pct"] = 0.0
    tr.tcfg.strategies["scalp"]["enabled"] = False     # scalp 도 같은 신호를 보므로 끄고 regular_momentum 만 본다
    clock[0] = et(11, 0)                               # 정규장
    mv.path = [1.00, 1.01, 1.02, 1.05, 1.08]            # 전날 종가(1.02) 대비 +5.9%, 고점 대비 밀림 없음
    market.set("PEN", 1.08, 1.085)
    mv.flow = [{"symbol": "PEN", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 6.0}]
    tr.tick()
    t = j.q("SELECT status, strategy, entry_session FROM trades WHERE symbol='PEN'")[0]
    assert t["status"] == "OPEN" and t["strategy"] == "regular_momentum" and t["entry_session"] == "REGULAR"


def test_regular_momentum_rejects_other_sessions(env):
    """regular_momentum 은 정규장이 아니면 조건이 맞아도 매수하지 않는다 (SESSIONS = {REGULAR})."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["runner_overnight"]["enabled"] = False
    tr.tcfg.strategies["scalp"]["enabled"] = False
    clock[0] = et(17, 0)                                # 애프터마켓
    mv.path = [1.00, 1.01, 1.02, 1.05, 1.08]
    market.set("PEN", 1.08, 1.085)
    mv.flow = [{"symbol": "PEN", "kind": "burst", "ts": "x", "text": "거래 터짐", "chg": 6.0}]
    tr.tick()
    assert j.q("SELECT * FROM trades") == []
    s = j.q("SELECT ok, reason FROM signals WHERE symbol='PEN' AND strategy='regular_momentum' "
           "ORDER BY ts DESC LIMIT 1")[0]
    assert s["ok"] == 0 and "매수 시간 아님" in s["reason"]


def test_unfilled_entry_cancelled_at_session_change(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 10_000
    market.set("PEN", 1.00, 1.025)           # 스프레드 2.5% → 중간가 근처 지정가, ask 가 높아 미체결
    clock[0] = et(3, 20)
    tr.tick()
    assert len(tr.working) == 1
    clock[0] = et(4, 1)                      # 데이 → 프리
    tr.tick()
    assert not tr.working
    assert j.q("SELECT status FROM trades")[0]["status"] == "CANCELED"
    assert ex.open_orders() == []


def test_stop_loss_and_forced_market_exit(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    # 손절가(−10%) 아래로 → 공격적 지정가 (bid × 0.99) 로 즉시 매도
    clock[0] = et(5, 0)
    market.set("PEN", 0.88, 0.90)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "손절" and t["pnl"] < 0


def test_forced_exit_market_order_when_no_quote_in_regular(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    clock[0] = et(9, 45)                     # 정규장, 매도 구간이지만 강제 청산 전 + 호가 없음 → 기다림
    market.set("PEN", 0, 0)
    tr.tick()
    assert not j.q("SELECT * FROM orders WHERE purpose='exit'")
    clock[0] = et(10, 1)                     # 러너는 개장 30분 뒤 강제 청산 → 호가 없으면 시장가
    tr.tick()
    o = j.q("SELECT * FROM orders WHERE purpose='exit'")
    assert o and o[-1]["type"] == "MARKET"


def test_kill_switch_blocks_entries_and_flatten_sells(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    ctl.update(kill=True)
    tr.tick()
    assert j.q("SELECT COUNT(*) AS n FROM trades")[0]["n"] == 0
    ctl.update(kill=False)
    tr._next.clear()
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"
    ctl.update(flatten=True)
    clock[0] = et(2, 0)
    tr.tick()
    assert j.q("SELECT exit_reason, status FROM trades")[0] == {"exit_reason": "수동 전량 청산", "status": "CLOSED"}
    tr.tick()
    assert ctl.load()["flatten"] is False


def test_runner_filters(env):
    tr, market, mv, clock, j, ctl, ex = env
    mv.run = [
        {"symbol": "PEN", "prev_close": 0.7, "close": 1.02, "change_pct": 45, "volume": 4e6, "close_loc": 0.9},
        {"symbol": "FADE", "prev_close": 1.0, "close": 1.4, "change_pct": 40, "volume": 4e6, "close_loc": 0.2},
        {"symbol": "THIN", "prev_close": 1.0, "close": 1.5, "change_pct": 50, "volume": 1e5, "close_loc": 0.9},
        {"symbol": "DILU", "prev_close": 1.0, "close": 1.5, "change_pct": 50, "volume": 9e6, "close_loc": 0.9},
        {"symbol": "PUMP", "prev_close": 1.0, "close": 2.0, "change_pct": 100, "volume": 9e6, "close_loc": 0.9},
        {"symbol": "OFFR", "prev_close": 1.0, "close": 1.5, "change_pct": 50, "volume": 9e6, "close_loc": 0.9},
    ]
    f = tr.fake_fund
    f.share_map.update({"THIN": 5e6, "DILU": 5e6, "PUMP": 5e6, "OFFR": 5e6, "FADE": 5e6})
    f.scores["DILU"] = 75
    f.flag_map["PUMP"] = ["상장 1년 이내", "해외 발행사(K3)", "발행주식 1,500만 주 미만"]
    mv.recent["OFFR"] = [{"form": "8-K", "items": "1.01", "accepted": et(0, 0).isoformat(),
                          "events": "REGISTERED_DIRECT,SECURITIES_PURCHASE_AGREEMENT"}]
    market.set("PEN", 1.03, 1.035)
    for s in ("FADE", "THIN", "DILU", "OFFR"):
        market.set(s, 1.50, 1.51)
    market.set("PUMP", 2.0, 2.01)
    tr.tick()
    sig = {r["symbol"]: r["reason"] for r in j.q("SELECT symbol, reason FROM signals")}
    assert "밀려 마감" in sig["FADE"]
    assert "회전" in sig["THIN"]
    assert "희석" not in sig["DILU"]              # 희석은 매수 이유에 넣지 않는다
    assert "펌프 위험" in sig["PUMP"]
    assert "증자 공시" in sig["OFFR"]
    assert set(t["symbol"] for t in j.q("SELECT symbol FROM trades")) == {"PEN", "DILU"}


def test_dilution_catalyst_and_ignition(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["runner_overnight"]["enabled"] = False
    tr.tcfg.strategies["dilution_catalyst"]["enabled"] = True
    tr.tcfg.strategies["day_ignition"]["enabled"] = True
    mv.closes.update({"ATMX": 1.50, "IGN": 2.0})
    market.set("ATMX", 1.58, 1.59)                     # +6%: 아직 덜 반영
    market.set("IGN", 2.20, 2.21)
    mv.filings = [
        {"symbol": "ATMX", "form": "8-K", "items": "1.02", "accepted": "", "session": "DAY",
         "trade_date": str(D), "insider_buy_usd": None, "events": "ATM_TERMINATED", "direction": 1},
        {"symbol": "IGN", "form": "4", "items": "", "accepted": "", "session": "DAY",
         "trade_date": str(D), "insider_buy_usd": 60_000, "events": "", "direction": 1},
    ]
    mv.path = [2.0, 2.02, 2.05, 2.1, 2.15, 2.18, 2.2]   # 데이마켓에서 +10% 움직이는 중
    tr.tick()
    rows = {r["symbol"]: r for r in j.q("SELECT * FROM trades")}
    assert rows["ATMX"]["strategy"] == "dilution_catalyst" and "ATM 종료" in rows["ATMX"]["reason"]
    assert rows["IGN"]["strategy"] == "day_ignition" and "내부자" in rows["IGN"]["reason"]


def test_day_dip_off_by_default(env):
    tr, *_ = env
    assert tr.tcfg.strategies["day_dip"]["enabled"] is False
    assert not tr.risk.strategy_enabled("day_dip")[0]


def test_exit_reprice_counts_once_per_order_and_final_limit(env):
    """한 처리 주기(실거래 PENDING_CANCEL)에 한 틱마다 재호가 횟수를 올리면 안 된다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.exit_reprice_seconds = 60
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    tid = j.q("SELECT id FROM trades")[0]["id"]
    clock[0] = et(9, 5)                      # 매도 구간
    market.set("PEN", 1.06, 1.07)
    ex.sync = lambda: None                   # 체결되지 않게
    ex.cancel = lambda oid: None             # 취소 요청이 '처리 중'으로 남는 상황
    tr.tick()
    for k in range(10):
        clock[0] = et(9, 7) + timedelta(seconds=5 * k)
        tr.tick()
    assert tr.exit_reprices.get(tid, 0) == 1


def test_bad_filing_while_holding_triggers_exit(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    clock[0] = et(5, 0)                       # 프리마켓, 아직 매도 구간 전
    mv.recent["PEN"] = [{"form": "424B5", "items": "", "accepted": et(4, 50).isoformat(),
                         "events": "TAKEDOWN"}]
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"].startswith("보유 중 악재 공시")


def test_unrealized_loss_counts_toward_daily_limit(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    tr.tcfg.max_daily_loss_usd = 20
    mv.run.append({"symbol": "NEW", "prev_close": 1, "close": 1.5, "change_pct": 50, "volume": 9e6,
                   "close_loc": 0.9})
    tr.fake_fund.share_map["NEW"] = 5e6
    market.set("NEW", 1.5, 1.505)
    market.set("PEN", 0.95, 0.96)              # 평가 손실 약 $22 (손절 −10% 전)
    clock[0] = et(1, 10)
    tr.tick()
    assert [t["symbol"] for t in j.q("SELECT symbol FROM trades")] == ["PEN"]
    assert any("평가 손실" in r["reason"] for r in j.q("SELECT reason FROM signals WHERE symbol='NEW'"))


def test_restart_recovers_working_orders(env, tmp_path):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 10_000
    market.set("PEN", 1.00, 1.025)
    tr.tick()
    assert len(tr.working) == 1
    ex2 = PaperExchange(market, 10_000, tmp_path / "paper.json")
    tr2 = Trader(ex2, j, SessionCalendar(), mv, tr.tcfg, ctl, clock=lambda: clock[0])
    assert list(tr2.working) == list(tr.working)
    market.set("PEN", 1.00, 1.01)            # 이제 체결 가능
    tr2.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"


def test_risk_sizing_daily_loss_and_auto_disable(tmp_path):
    tcfg = TradingConfig()
    tcfg.strategies["runner_overnight"]["enabled"] = True
    tcfg.strategies["day_ignition"]["enabled"] = True
    j = Journal(tmp_path / "r.db")
    risk = Risk(tcfg, j, Control(tmp_path))
    # 계좌 1만$: 금액 상한 $300, 갭 35% 기준 손실 ≤ $100 → 100 / 0.35 = 285주
    assert risk.size("runner_overnight", 1.0, 0.90, Account(10_000, 10_000)) == 285
    assert risk.size("runner_overnight", 1.0, 0.50, Account(10_000, 10_000)) == 200   # 손절폭 0.5 > 갭 0.35
    for i in range(20):
        tid = j.open_trade(strategy="day_ignition", symbol=f"S{i}", trade_date=str(D), planned_qty=10,
                           stop=0.9, target=1.2, sell_from=et(4, 0), deadline=et(9, 30), reason="", now=et(1, 0))
        j.record_entry_fill(tid, 10, 1.0, "DAY", et(1, 0))
        j.record_exit_fill(tid, 10, 0.98, "PRE", et(5, 0))
    ok, why = risk.strategy_enabled("day_ignition")
    assert not ok and "자동 정지" in why
    tcfg.max_daily_loss_usd = 3
    assert risk.can_enter("runner_overnight", "X", str(D), []).startswith("영업일 손실 한도 도달")


def test_can_enter_rejects_blocked_symbol(tmp_path):
    tcfg = TradingConfig()
    tcfg.strategies["runner_overnight"]["enabled"] = True
    j = Journal(tmp_path / "r.db")
    ctl = Control(tmp_path)
    risk = Risk(tcfg, j, ctl)
    assert risk.can_enter("runner_overnight", "JYD", str(D), []) is None
    ctl.update(block_symbol="jyd")                         # 소문자로 넣어도 대문자로 비교
    assert risk.can_enter("runner_overnight", "JYD", str(D), []) == "종목 금지됨"
    assert risk.can_enter("runner_overnight", "OTHER", str(D), []) is None   # 다른 종목은 영향 없음
    ctl.update(unblock_symbol="JYD")
    assert risk.can_enter("runner_overnight", "JYD", str(D), []) is None


def test_can_enter_allows_retry_after_canceled_entries(tmp_path):
    tcfg = TradingConfig()
    tcfg.strategies["runner_overnight"]["enabled"] = True
    j = Journal(tmp_path / "r.db")
    risk = Risk(tcfg, j, Control(tmp_path))
    for _ in range(3):
        tid = j.open_trade(strategy="runner_overnight", symbol="JYD", trade_date=str(D), planned_qty=30,
                           stop=1.6, target=2.0, sell_from=et(4, 0), deadline=et(9, 30), reason="", now=et(1, 0))
        j.entry_finished(tid)
    assert risk.can_enter("runner_overnight", "JYD", str(D), []) is None


def test_can_enter_blocks_symbol_used_by_another_strategy_today(tmp_path):
    tcfg = TradingConfig()
    tcfg.strategies["runner_overnight"]["enabled"] = True
    tcfg.strategies["scalp"]["enabled"] = True
    j = Journal(tmp_path / "r.db")
    risk = Risk(tcfg, j, Control(tmp_path))
    tid = j.open_trade(strategy="scalp", symbol="JYD", trade_date=str(D), planned_qty=30,
                       stop=1.6, target=2.0, sell_from=et(4, 0), deadline=et(9, 30), reason="", now=et(1, 0))
    j.entry_finished(tid)
    assert "다른 전략" in risk.can_enter("runner_overnight", "JYD", str(D), [])
    assert risk.can_enter("scalp", "JYD", str(D), []) is None
    assert risk.can_enter("runner_overnight", "OTHER", str(D), []) is None


def test_canceled_trade_keeps_attempt_session(tmp_path):
    """매수가 안 붙어 CANCELED 로 끝나도 어느 세션에 시도했는지는 내역에 남아야 한다 (entry_session 은 체결 때만 찍힘)."""
    j = Journal(tmp_path / "r.db")
    tid = j.open_trade(strategy="runner_overnight", symbol="JYD", trade_date=str(D), planned_qty=30,
                       stop=1.6, target=2.0, sell_from=et(4, 0), deadline=et(9, 30), reason="", now=et(1, 0),
                       session="DAY")
    j.entry_finished(tid)
    t = j.trade(tid)
    assert t["status"] == "CANCELED" and t["entry_session"] is None and t["attempt_session"] == "DAY"


def test_paper_partial_fill_and_reject():
    m = FakeMarket()
    m.set("A", 1.0, 1.01, size=100)
    import tempfile
    from pathlib import Path
    ex = PaperExchange(m, 1000, Path(tempfile.mkdtemp()) / "p.json")
    o = ex.place("A", "BUY", 250, 1.01)
    assert o["filled"] == 100 and o["status"] == "OPEN"
    ex.sync()
    ex.sync()
    assert ex.order(o["order_id"])["status"] == "FILLED"
    assert ex.place("A", "SELL", 1000, 1.0)["status"] == "REJECTED"   # 보유보다 많이 매도
    assert ex.positions()["A"][0] == 250


def test_modify_lineage_sums_fills_across_ids(env):
    """원주문 일부 체결 → 가격 정정(새 id) → 나머지 체결. 체결 합계와 평균가가 맞아야 한다."""
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    tr.tick()
    qty = j.q("SELECT qty FROM trades")[0]["qty"]
    clock[0] = et(9, 5)                              # 매도 구간
    market.set("PEN", 1.10, 1.12, size=100)          # 첫 주문은 100주만 체결
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["remaining"] == qty - 100
    w = next(iter(tr.working.values()))
    market.set("PEN", 1.05, 1.06, size=10_000)       # 가격이 내려가 기존 매도가(1.10)에는 안 팔림
    clock[0] = et(9, 6, ) + timedelta(seconds=30)    # 재호가 주기(60초) 경과 → 정정
    tr.tick()
    assert len(w.ids) == 2 and ex.order(w.ids[0])["status"] == "REPLACED"
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exited_qty"] == qty
    expected = (100 * 1.10 + (qty - 100) * 1.05) / qty
    assert abs(t["exit_price"] - expected) < 1e-9
    statuses = {r["status"] for r in j.q("SELECT status FROM orders WHERE purpose='exit'")}
    assert statuses == {"REPLACED", "FILLED"}


def test_cancel_rejected_is_retried(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 60
    tr.tcfg.entry_reprice_limit = 0                    # 재호가 없이 곧바로 취소하는 경로만 본다
    market.set("PEN", 1.00, 1.025)                    # 미체결로 남는 매수
    clock[0] = et(1, 0)
    tr.tick()
    calls = []
    ex.cancel = lambda oid: calls.append(oid) or "cancel-1"
    real_order = ex.order
    ex.order = lambda oid: {"order_id": oid, "status": "OP_REJECTED", "filled": 0, "avg_price": None} \
        if oid == "cancel-1" else real_order(oid)
    clock[0] = et(1, 2)
    tr.tick()                                         # TTL 경과 → 취소 요청
    assert len(calls) == 1
    clock[0] = et(1, 2, ) + timedelta(seconds=5)
    tr.tick()                                         # 다음 조회에서 취소 거부(CANCEL_REJECTED) 확인 → 바로 다시 취소
    assert len(calls) == 2


def test_scale_out_then_trailing_stop(env):
    """익절가에서 절반 매도 → 나머지는 본전 손절 + 고점 대비 −8% 트레일링, '매도 구간'에도 팔지 않는다."""
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    qty, entry = t["qty"], t["entry_price"]
    assert t["scale_out"] == 0.5 and t["trail_pct"] == 8.0
    clock[0] = et(5, 0)
    market.set("PEN", 1.20, 1.21)                     # +16% > 익절 12%
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["scaled"] == 1 and t["remaining"] == qty - qty // 2 and t["status"] == "OPEN"
    assert t["stop"] == entry                          # 나머지는 본전 손절
    clock[0] = et(9, 5)                                # 매도 구간이지만 트레일링 중 → 유지
    market.set("PEN", 1.40, 1.41)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "OPEN" and t["high_water"] == 1.40
    clock[0] = et(9, 40)
    market.set("PEN", 1.28, 1.29)                      # 고점 1.40 × 0.92 = 1.288 아래
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"].startswith("익절(분할) + 트레일링 스톱")
    assert t["exited_qty"] == qty and t["pnl"] > 0


def test_no_scale_when_full_take_profit(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.strategies["runner_overnight"]["scale_out_pct"] = 1.0
    tr.strategies["runner_overnight"].p = tr.tcfg.strategies["runner_overnight"]
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    clock[0] = et(5, 0)
    market.set("PEN", 1.20, 1.21)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "익절"


class FakeStream:
    def __init__(self):
        self.healthy, self.events, self.resync, self.pinned = True, [], False, set()
        self.last_error = ""

    def pin(self, syms): self.pinned = set(syms)
    def take_resync(self):
        r, self.resync = self.resync, False
        return r
    def order_events(self):
        out, self.events = self.events, []
        return out
    def has_events(self): return bool(self.events)


def test_stream_events_drive_order_polling(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 10_000
    tr.tcfg.order_poll_fallback_seconds = 30
    st = tr.stream = FakeStream()
    market.set("PEN", 1.00, 1.025)                    # 미체결 매수
    tr.tick()
    (oid,) = list(tr.working)
    calls = []
    real = ex.order
    ex.order = lambda o: calls.append(o) or real(o)
    clock[0] = et(1, 0, ) + timedelta(seconds=10)
    tr.tick()
    assert calls == [] and st.pinned == {"PEN"}       # 이벤트 없음 + 30초 안 → REST 조회 안 함
    st.events = [("PARTIAL_FILL", {"orderId": oid})]
    clock[0] += timedelta(seconds=5)
    tr.tick()
    assert calls == [oid]
    clock[0] += timedelta(seconds=40)                 # 30초 지나면 이벤트 없어도 확인
    tr.tick()
    assert calls == [oid, oid]
    st.healthy = False                                # 끊기면 매 틱 REST
    clock[0] += timedelta(seconds=5)
    tr.tick()
    assert len(calls) == 3


def test_backstop_placed_resized_after_scale_and_cancelled_before_exit(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    tr.tick()                                         # 매수 체결 다음 틱에 안전망
    t = j.q("SELECT * FROM trades")[0]
    st = ex.state["stops"][t["backstop_id"]]
    assert st["qty"] == t["remaining"] and st["status"] == "WATCHING"
    assert abs(st["trigger"] - t["stop"] * 0.97) < 1e-9 and abs(st["limit"] - st["trigger"] * 0.92) < 1e-9
    clock[0] = et(5, 0)
    market.set("PEN", 1.20, 1.21)                     # 분할 익절 → 수량·손절가(본전) 바뀜 → 안전망 다시 걸기
    tr.tick()
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert ex.state["stops"][next(iter(ex.state["stops"]))]["status"] == "CANCELED"
    new = ex.state["stops"][t["backstop_id"]]
    assert new["qty"] == t["remaining"] and abs(new["trigger"] - t["entry_price"] * 0.97) < 1e-9
    clock[0] = et(9, 40)
    market.set("PEN", 1.10, 1.11)                     # 고점 1.20 −8% 아래 → 트레일링, 팔기 전에 안전망 취소
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["backstop_id"] is None
    assert all(s["status"] == "CANCELED" for s in ex.state["stops"].values())


def test_backstop_fires_while_bot_down_and_is_adopted(env, tmp_path):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    tr.tick()
    qty = j.q("SELECT qty FROM trades")[0]["qty"]
    # 봇이 꺼진 사이 급락 → 토스 서버가 조건주문 발동 (모의: sync 가 서버 역할)
    clock[0] = et(5, 0)
    market.set("PEN", 0.88, 0.89)                     # 감시가 0.9036 아래, 지정가 0.83 위
    ex.sync()
    assert ex.positions().get("PEN") is None          # 이미 팔림
    tr2 = Trader(PaperExchange(market, 10_000, tmp_path / "paper.json"), j, SessionCalendar(), mv, tr.tcfg, ctl,
                 clock=lambda: clock[0])
    tr2.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "서버 손절 안전망 발동" and t["exited_qty"] == qty
    sells = j.q("SELECT * FROM orders WHERE purpose='exit'")
    assert len(sells) == 1                             # 봇이 또 팔지 않았다


# ---------- 독립 리뷰에서 나온 시나리오 ----------
def _hold_and_start_exit(tr, market, clock, j, ex, bid=1.10):
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    clock[0] = et(9, 5)                               # 매도 구간
    real_sync = ex.sync
    ex.sync = lambda: None                            # 일단 안 팔리게
    market.set("PEN", bid - 0.05, bid - 0.04)
    tr.tick()
    w = next(iter(tr.working.values()))
    return w, real_sync


def test_replace_rejected_keeps_following_original(env):
    tr, market, mv, clock, j, ctl, ex = env
    w, real_sync = _hold_and_start_exit(tr, market, clock, j, ex)
    real_order = ex.order
    ex.modify = lambda oid, price: "rej-1"            # 정정 요청 기록만 생기고 거부됨
    ex.order = lambda oid: {"order_id": oid, "status": "OP_REJECTED", "filled": 0, "avg_price": None} \
        if oid == "rej-1" else real_order(oid)
    clock[0] += timedelta(seconds=70)
    tr.tick()                                         # 재호가 → 거부 기록
    assert w.ids[-1] == "rej-1"
    ex.sync = real_sync
    clock[0] += timedelta(seconds=5)
    tr.tick()                                         # 거부 확인 → 원주문으로 돌아가 체결 추적
    assert w.current == w.order_id
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exited_qty"] == t["qty"]


def test_modify_timeout_adopts_successor(env):
    tr, market, mv, clock, j, ctl, ex = env
    w, real_sync = _hold_and_start_exit(tr, market, clock, j, ex)
    real_modify = ex.modify
    holder = {}

    def modify_then_timeout(oid, price):
        holder["new"] = real_modify(oid, price)       # 토스에서는 정정됨
        raise TimeoutError("read timeout")            # 응답만 못 받음
    ex.modify = modify_then_timeout
    clock[0] += timedelta(seconds=70)
    tr.tick()
    clock[0] += timedelta(seconds=5)
    ex.sync = real_sync
    tr.tick()                                         # 원주문 REPLACED + 후속 모름 → 열린 주문에서 찾음
    assert holder["new"] in w.ids
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "CLOSED" and t["exited_qty"] == t["qty"]


def test_restart_unsticks_exiting_trade_without_order(env, tmp_path):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    tid = j.q("SELECT id FROM trades")[0]["id"]
    j.set_exiting(tid, "손절")                       # 매도 주문을 내기 직전에 죽은 상황
    Trader(PaperExchange(market, 10_000, tmp_path / "paper.json"), j, SessionCalendar(), mv, tr.tcfg, ctl,
           clock=lambda: clock[0])
    assert j.trade(tid)["status"] == "OPEN"


def test_paper_sell_modify_not_blocked_by_cash(tmp_path):
    m = FakeMarket()
    m.set("A", 1.0, 1.01, size=10_000)
    ex = PaperExchange(m, 1000, tmp_path / "p.json")
    ex.place("A", "BUY", 900, 1.01)
    m.set("A", 0.90, 0.91)
    o = ex.place("A", "SELL", 900, 1.20)              # 안 팔림
    new = ex.modify(o["order_id"], 1.15)              # 현금 $90 < 매도금액이어도 정정 가능
    assert ex.order(new)["status"] == "OPEN"


def test_scale_out_order_escalates_to_full_stop(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    clock[0] = et(5, 0)
    ex.sync = lambda: None                            # 분할 익절 주문이 안 팔린 채로
    market.set("PEN", 1.20, 1.21)
    tr.tick()
    w = next(iter(tr.working.values()))
    assert w.scale and not w.aggressive
    market.set("PEN", 0.85, 0.86)                     # 손절가(−10%) 아래로 급락
    clock[0] += timedelta(seconds=70)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert "손절" in t["exit_reason"]                 # 사유가 손절로 바뀌고 분할 주문은 취소
    assert w.cancel_sent


def test_exit_rejections_back_off(env):
    tr, market, mv, clock, j, ctl, ex = env
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    calls = []

    def reject(sym, side, qty, price):
        calls.append(side)
        return {"order_id": f"r{len(calls)}", "symbol": sym, "side": side, "type": "LIMIT", "qty": qty,
                "price": price, "status": "REJECTED", "filled": 0, "avg_price": None}
    ex.place = reject
    clock[0] = et(9, 5)
    market.set("PEN", 1.05, 1.06)
    for k in range(10):                               # 5초 간격 10틱
        clock[0] += timedelta(seconds=5)
        tr.tick()
    assert len(calls) <= 3                            # 매 틱 재주문하지 않는다 (30초, 60초 …)


def test_unfilled_entry_follows_ask_once_before_cancel(env):
    """지정가가 안 붙으면 취소하지 않고 최우선 매도호가로 한 번 따라가 체결한다 (10/27 진입 8건 중 1건만 체결)."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 60
    market.set("PEN", 1.00, 1.04)                     # 스프레드 4% → 중간가 지정가라 안 붙음
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "PENDING"
    first = next(iter(tr.working.values()))
    assert first.limit0 == pytest.approx(first.limit0) and first.limit0 < 1.04
    clock[0] += timedelta(seconds=61)
    tr.tick()
    ids = j.q("SELECT order_id, status, price FROM orders WHERE purpose='entry' ORDER BY rowid")
    assert len(ids) == 2 and ids[-1]["price"] == pytest.approx(1.04)
    assert ex.order(ids[0]["order_id"])["status"] == "REPLACED"
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["status"] == "OPEN" and t["entry_price"] == pytest.approx(1.04)


def test_entry_reprice_gives_up_when_ask_jumps(env):
    """호가가 처음 지정가보다 entry_chase_pct 넘게 뛰면 추격하지 않고 취소한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 60
    market.set("PEN", 1.00, 1.04)
    tr.tick()
    clock[0] += timedelta(seconds=61)
    market.set("PEN", 1.03, 1.08)                     # ask 1.08 > 중간가 지정가(1.022) + 2%
    tr.tick()
    assert next(iter(tr.working.values())).cancel_sent
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "CANCELED"
    assert ex.open_orders() == []


def test_entry_reprice_happens_only_once(env):
    """따라가도 안 붙으면 그다음 TTL 에는 취소한다 (무한 추격 금지)."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.entry_ttl_seconds = 60
    market.set("PEN", 1.00, 1.04)
    tr.tick()
    clock[0] += timedelta(seconds=61)
    market.set("PEN", 1.00, 1.04, size=1)             # 호가는 그대로, 최우선 잔량만 1주 → 정정은 되고 미체결
    tr.tick()
    assert len(next(iter(tr.working.values())).ids) == 2
    clock[0] += timedelta(seconds=61)
    tr.tick()                                        # 두 번째 TTL: 더는 따라가지 않고 취소
    assert tr.entry_reprices[next(iter(tr.entry_reprices))] == 1
    tr.tick()
    assert not tr.working


def test_partial_fills_merge_into_one_alert(env):
    """호가 잔량 때문에 50주 + 나머지로 나뉘어 체결돼도 알림은 한 줄 (GCTK 알림 2개 문제)."""
    tr, market, mv, clock, j, ctl, ex = env
    sent = []

    class _N:
        def send(self, text, **kw): sent.append(text)

    tr.notifier = _N()
    market.set("PEN", 1.03, 1.035, size=50)      # 최우선 잔량 50주 → 부분 체결
    tr.tick()
    assert [m for m in sent if "매수" in m] == []   # 아직 다 안 채워졌으니 기다린다
    market.set("PEN", 1.03, 1.035)                  # 잔량 충분 → 나머지 체결
    tr.tick()
    buys = [m for m in sent if "매수" in m]
    assert len(buys) == 1 and "매수" in buys[0]


def test_hard_stop_override_50_percent(env):
    """손절을 −50%로 넓히면 수량도 그만큼 줄고, −50%에서 하드 손절된다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.stop_loss_pct_override = 50.0
    tr.tcfg.flatten_kst = ""
    tr.tcfg.entry_cutoff_kst = ""
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["stop"] == pytest.approx(1.035 * 0.5)
    assert t["qty"] == int(100 // (1.035 * 0.5))          # 위험예산 ÷ 50% 손절폭
    clock[0] = et(5, 0)
    market.set("PEN", 0.50, 0.51)                          # −50% 아래
    tr.tick()
    assert "손절" in j.q("SELECT exit_reason FROM trades")[0]["exit_reason"]


def test_flatten_before_korean_open(env):
    """08:20 KST(19:20 ET)부터 전량 청산 — 08:50(한국장 전)에는 현금이어야 한다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.flatten_kst = "08:20"
    tr.tcfg.entry_cutoff_kst = "08:10"
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    t0 = j.q("SELECT id FROM trades")[0]["id"]
    far = (clock[0] + timedelta(days=2)).isoformat()
    j.db.execute("UPDATE trades SET sell_from=?, deadline=? WHERE id=?", (far, far, t0))
    j.db.commit()
    clock[0] = et(19, 19)                                  # 08:19 KST → 아직 보유
    market.set("PEN", 1.05, 1.06)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"
    clock[0] = et(19, 21)                                  # 08:21 KST → 정리
    market.set("PEN", 1.05, 1.06)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] in ("CLOSED", "EXITING")


def test_no_rebound_exit_only_on_volume_and_dollar_dump(env):
    """시간이 지나고 반등·매집이 없어도, 거래량·거래대금이 실린 던지기일 때만 청산."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.flatten_kst = ""
    tr.tcfg.entry_cutoff_kst = ""
    tr.tcfg.no_rebound_minutes = 180
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    row = j.q("SELECT no_rebound_at FROM trades")[0]
    assert row["no_rebound_at"]                                   # 판정 시각이 저장된다 (재시작해도 이어감)
    mv.bars = _dump_bars(price=1.0)
    clock[0] = et(4, 5)                                           # 3시간 뒤 (프리마켓)
    market.set("PEN", 1.00, 1.01)
    tr.tick()
    assert "반등" in j.q("SELECT exit_reason FROM trades")[0]["exit_reason"]


def test_no_rebound_holds_while_volume_and_dollar_are_thin(env):
    """시간 손절도 거래량·거래대금을 본다 — 마른 하락은 매집이라 들고 간다.

    2026-10-28~30 실기록: '반등·매집 없음'으로 잘라낸 13건 모두 청산 직후 반등 (1시간 평균 +2.1%),
    거래량·대금이 함께 터진 음봉은 0건이었다."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.flatten_kst = ""
    tr.tcfg.entry_cutoff_kst = ""
    tr.tcfg.no_rebound_minutes = 180
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    mv.bars = _thin_bars()
    clock[0] = et(4, 5)
    market.set("PEN", 1.00, 1.01)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"


def test_no_rebound_keeps_position_when_accumulating(env):
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.flatten_kst = ""
    tr.tcfg.entry_cutoff_kst = ""
    tr.tcfg.no_rebound_minutes = 180
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    mv.flow = [{"symbol": "PEN", "kind": "steady", "ts": clock[0].isoformat()}]
    clock[0] = et(4, 5)
    market.set("PEN", 1.02, 1.03)
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] == "OPEN"


def test_scalp_sells_half_then_trails_the_rest(env):
    """고정 익절로 전량 팔지 않는다 — +10%에서 절반만 팔고, 나머지는 고점 대비 −2%에서 청산."""
    tr, market, mv, clock, j, ctl, ex = env
    tr.tcfg.flatten_kst = ""
    tr.tcfg.entry_cutoff_kst = ""
    for n in tr.tcfg.strategies:                        # 스캘프 단독으로 본다
        tr.tcfg.strategies[n]["enabled"] = (n == "scalp")
    tr.tcfg.strategies["scalp"]["entry_discount_pct"] = 0.0   # 즉시 체결 (할인은 따로 테스트)
    mv.flow = [{"symbol": "PEN", "kind": "burst", "text": "거래 터짐", "chg": 15.0}]
    market.set("PEN", 1.03, 1.035)
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    qty = t["qty"]
    assert t["scale_out"] == 0.5 and t["trail_pct"] == 2.0
    clock[0] = et(1, 30)                              # 강제 청산 시각 전
    market.set("PEN", 1.16, 1.17)                     # +12% → 목표 초과, 고점 갱신
    tr.tick()
    t = j.q("SELECT * FROM trades")[0]
    assert t["scaled"] == 1 and t["remaining"] == qty - qty // 2   # 절반만 팔고 나머지 유지
    clock[0] = et(1, 40)
    market.set("PEN", 1.12, 1.13)                     # 고점(1.16) 대비 −3% → 나머지 청산
    tr.tick()
    assert j.q("SELECT status FROM trades")[0]["status"] in ("CLOSED", "EXITING")


def test_alert_limit_sessions_setting_limits_sessions(env):
    from pennybot.trading.alertlimit import AlertLimit

    tr, market, mv, clock, journal, ctl, ex = env
    tr.tcfg.strategies["alert_limit"]["sessions"] = ["DAY"]
    clock[0] = et(5, 0)
    market.set("PEN", 1.04, 1.06)
    tr.tcfg.strategies["alert_limit"]["enabled"] = True
    tr.tcfg.strategies["alert_limit"]["min_price"] = 0.01
    tr.strategies = {"alert_limit": AlertLimit(tr.tcfg.strategies["alert_limit"])}
    opened = (clock[0] - timedelta(seconds=10)).isoformat()
    mv.q = lambda sql, args=(): [("PEN", 1.0, opened, "알림가 1.05", 1.05)]
    tr.scan_and_enter(clock[0], D, "PRE")
    assert journal.q("SELECT id FROM trades WHERE strategy='alert_limit'") == []


def test_alert_limit_day_order_ttl_runs_to_session_end(env):
    from pennybot.trading.trader import Working

    tr, market, mv, clock, journal, ctl, ex = env
    placed = et(22, 0, PREV)                      # 데이마켓 한가운데 (미 동부)
    tr.cal.refresh(placed)
    assert tr.cal.classify(placed)[1] == "DAY"
    tid = journal.open_trade(strategy="alert_limit", symbol="PEN", trade_date=D.isoformat(), planned_qty=1,
                             stop=0.5, target=2.0, sell_from=placed, deadline=placed, reason="t", now=placed)
    w = Working("o1", tid, "entry", "PEN", "BUY", placed)
    tr.tcfg.strategies["alert_limit"]["hold_until_session_end"] = ["DAY"]
    assert tr._entry_ttl(w) > 3 * 3600            # 3분이 아니라 세션 끝(04:00 ET)까지
    tr.tcfg.strategies["alert_limit"]["hold_until_session_end"] = []
    assert tr._entry_ttl(w) == 180
