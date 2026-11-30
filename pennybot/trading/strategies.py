"""페니 급등주 전략. (처음 구조 '데이마켓에 사서 그날 밤 판다'는 2026-11-15 에 버림 — 아래 데이마켓 전략 넷은 기본 꺼짐)

급등주는 평균적으로 장중에 되밀리고(소형주 +50% 갭 3,133건 연구), 급등 직후 회사가 주식을 파는 일이 많다.
그래서 (1) 개장 전 개인 매수세가 몰릴 때 팔고, (2) '지금 주식을 팔 수 없는' 회사만 고르는 것이 핵심이다.

  runner_overnight  : 전날 급등(+30%↑, 고가권 마감, 거래 회전 큼) + 희석 여력 낮음 → 데이마켓 매수 → 개장 무렵 매도
  dilution_catalyst : ATM 종료 · 증자 등록 철회 · 공모 철회 · 자사주 매입 공시 → 데이마켓 매수 → 프리마켓~개장 매도
  day_ignition      : 아시아 시간(데이마켓)에 새 호재 공시나 토스 거래대금 상위로 막 움직이기 시작 → 미국 군중보다 먼저
  day_dip           : 데이마켓 급락 반등 (기본 꺼짐 — 페니주 급락은 증자·펌프 붕괴인 경우가 많다)

모든 숫자는 백테스트 전 초안 (config.trading.strategies).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as dtime
from datetime import timedelta

from ..screener import edgar as ed
from ..sessions import DAY, ET, PRE, REGULAR, AFTER, SessionCalendar

POSITIVE_DILUTION = {"ATM_TERMINATED", "REGISTRATION_WITHDRAWN", "OFFERING_TERMINATED", "BUYBACK"}
POSITIVE_NEWS = {"MATERIAL_CONTRACT", "COMPLIANCE_REGAINED", "FDA_APPROVAL", "MATERIAL_NEWS"}
FINANCING_WORDS = {"ATM_NEW", "REGISTERED_DIRECT", "PUBLIC_OFFERING", "SECURITIES_PURCHASE_AGREEMENT",
                   "PRIVATE_PLACEMENT", "EQUITY_LINE", "TAKEDOWN"}
STRATEGY_KO = {
    "runner_overnight": "러너 오버나이트",
    "dilution_catalyst": "희석 촉매",
    "day_ignition": "데이 점화",
    "day_dip": "급락 반등",
    "regular_momentum": "정규장 모멘텀",
    "scalp": "플래시 스캘프",
    "steady_trend": "매집 스텝업",
    "squeeze": "공매도 스퀴즈",
    "news": "뉴스 단타",
    "session_gap": "데이-프리 가격차",
    "accumulation": "매집 포착",
    "reversal": "역추세 반등",
    "combined": "눌림+촉매 통합",
    "pullback": "눌림 매수",
    "rebound": "역추세 반등",
    "surge": "급등 추격",
    "pump": "급등 눌림",
    "session_pop": "세션 터짐 눌림",
    "day_handoff": "데이 거래량 핸드오프",
    "after_dip": "애프터 눌림 마감 반등",
    "wave2_b1": "2차 파동 B1",
    "alert_limit": "A1 알림 지정가",
    "catalyst_pullback": "호재·내부자 눌림",
    "premarket_turnover_breakout": "A. 프리마켓 회전 돌파",
    "open_vwap_hold": "B. 개장 후 첫 눌림 VWAP 홀드",
    "overnight_no_dilution_hold": "C. 오버나이트 무희석 지속",
    "offering_support_bounce": "D. 오퍼링 가격 지지 반등 (실험)",
    "theme_chain": "E. 동종 테마 연쇄 (실험)",
}
# 대시보드에서 비슷한 전략끼리 묶어 보여 주는 이름 (2026-11-18). 순서 = 화면 순서.
STRATEGY_GROUP = {
    "전략 7개 (11/19 조건표)": ["pump", "catalyst_pullback", "news", "scalp", "runner_overnight", "squeeze", "reversal"],
    "신규 전략 5개 (실험)": ["premarket_turnover_breakout", "open_vwap_hold", "overnight_no_dilution_hold", "offering_support_bounce", "theme_chain"],
    "꺼 둔 전략": ["pullback", "rebound", "surge", "session_pop", "day_ignition", "dilution_catalyst", "day_dip", "regular_momentum",
                "steady_trend", "session_gap", "accumulation", "day_handoff", "after_dip", "wave2_b1", "alert_limit", "combined"],
}
GROUP_OF = {n: g for g, ns in STRATEGY_GROUP.items() for n in ns}
GROUP_ORDER = list(STRATEGY_GROUP)
SESSION_KO = {"DAY": "데이마켓", "PRE": "프리마켓", "REGULAR": "정규장", "AFTER": "애프터마켓", "CLOSED": "휴장"}
LABEL = {"ATM_TERMINATED": "ATM 종료", "REGISTRATION_WITHDRAWN": "증자 등록 철회",
         "OFFERING_TERMINATED": "공모 철회", "BUYBACK": "자사주 매입"}


def next_day_open(ref: datetime) -> datetime:
    """세션 상관없이 들어가는 전략들의 최종 안전망 — 애프터마켓 중이라고 거기서 끊지 않고, 다음 데이마켓
    (그날 20:00 ET, 미국인 거의 없는 한국 낮 시간) 시작되기 직전까지는 들고 갈 수 있게. 이미 지났으면 다음날 20시."""
    d = ref.astimezone(ET)
    start = datetime.combine(d.date(), dtime(20, 0), tzinfo=ET)
    return start if start > d else start + timedelta(days=1)


@dataclass
class Plan:
    strategy: str
    symbol: str
    ok: bool
    reason: str
    score: float = 0.0
    price: float = 0.0          # 매수 지정가
    stop: float = 0.0
    target: float = 0.0
    sell_from: datetime | None = None
    deadline: datetime | None = None
    scale_out: float = 1.0      # 익절가에서 팔 비율 (1 = 전량)
    trail_pct: float = 0.0      # 분할 익절 후 나머지: 고점 대비 이만큼 빠지면 청산 (0 = 없음)
    context: dict = field(default_factory=dict)   # 매매일지용 상세 근거 (reason 문구로는 안 남는 raw 값들)


@dataclass
class Ctx:
    now: datetime
    trade_date: date
    session: str
    cal: SessionCalendar
    mv: object                       # MarketView
    tcfg: object                     # TradingConfig
    fund: object = None              # Fundamentals (없으면 희석 프로필 없이)
    held: set = field(default_factory=set)

    def bound(self, session: str):
        return self.cal.bounds(self.trade_date, session)

    @property
    def regular_open(self) -> datetime:
        return self.bound(REGULAR)[0]


FLOW_KO = {"burst": "거래 터짐", "steady": "꾸준한 거래 유입", "after_move": "애프터 누적 상승",
           "bottom_bounce": "바닥 재반등", "early20": "정규장 전 +20% 돌파", "flow2": "2차 거래대금 재유입",
           "spike_up": "1분봉 급등"}


def day_context(sym: str, ctx: Ctx) -> dict | None:
    q = getattr(ctx.mv, "q", None)
    if q is None:
        return None
    rows = q("SELECT high, low, close, volume FROM bars_1m WHERE symbol=? AND trade_date=? AND ts<=? ORDER BY ts",
             (sym, ctx.trade_date.isoformat(), ctx.mv._asof()))
    if len(rows) < 5:
        return None
    vol = sum(r[3] for r in rows) or 1.0
    return {"high": max(r[0] for r in rows), "low30": min(r[1] for r in rows[-30:]),
            "vwap": sum(r[2] * r[3] for r in rows) / vol}


def flow_reason(kind: str | None, text: str | None, chg: float | None, action: str = "눌림 매수",
                dc: dict | None = None, price: float | None = None) -> str:
    import re
    bits = []
    if dc and price:
        bits.append(f"고점 대비 {(price / dc['high'] - 1) * 100:+.0f}% 눌림")
        bits.append("VWAP 아래" if price < dc["vwap"] else "VWAP 위")
    bits.append(FLOW_KO.get(kind or "", "수급 신호") + (f" {chg:+.0f}%" if chg is not None else ""))
    m = re.search(r"\(([^)]+)\)", text or "")
    if m:
        bits.append(m.group(1))
    return f"{' · '.join(bits)} → {action}"


def events_of(f: dict) -> set[str]:
    return set((f.get("events") or "").split(",")) - {""}


def quote_check(sym: str, ctx: Ctx):
    b = ctx.mv.book(sym)
    if b is None or not b.has_quote:
        return b, f"{SESSION_KO.get(ctx.session, ctx.session)} 호가 없음"
    cap = ctx.tcfg.spread_cap(ctx.session)
    if b.spread_pct > cap:
        return b, f"스프레드 {b.spread_pct:.1f}% (세션 기준 {cap:.1f}%)"
    return b, None


def chase_guard(sym: str, price: float, ctx: Ctx) -> str | None:
    t = ctx.tcfg
    if not getattr(t, "chase_guard", False):
        return None
    q = getattr(ctx.mv, "q", None)
    if q is None or price <= 0:
        return None
    rows = q("SELECT high, close, low, volume FROM bars_1m WHERE symbol=? AND trade_date=? AND ts<=? ORDER BY ts",
             (sym, ctx.trade_date.isoformat(), ctx.mv._asof()))
    if len(rows) < 10:
        return None
    vol = sum(v for _, _, _, v in rows) or 1.0
    vwap = sum(c * v for _, c, _, v in rows) / vol
    day_high = max(h for h, _, _, _ in rows)
    low30 = min(r[2] for r in rows[-30:])
    if price < vwap and price < low30 * 1.01:
        return f"VWAP 아래 + 저점 이탈 (최근 저점 {low30:.4f})"
    up = 0
    for k in range(len(rows) - 1, 0, -1):
        if rows[k][1] > rows[k - 1][1]:
            up += 1
        else:
            break
    hi_pct = getattr(t, "chase_guard_high_pct", 1.0)
    vw_pct = getattr(t, "chase_guard_vwap_pct", 3.0)
    if price >= day_high * (1 - hi_pct / 100) and price >= vwap * (1 + vw_pct / 100):
        return f"고점 추격 (고점 −{hi_pct:g}% 이내 + VWAP +{vw_pct:g}% 이상)"
    if up >= 3 and price >= vwap * 1.02:
        return f"수직 상승 직후 (연속 상승 {up}분)"
    return None


def dilution_gate(sym: str, price: float, ctx: Ctx, has_catalyst: bool, max_flags: int = 2) -> tuple[str | None, str]:
    """(탈락 사유 또는 None, 설명). 희석 프로필이 있으면 그것으로, 없으면 수집기 공시로 판단.
    희석 점수 자체로는 더는 거르지 않는다 (RENT 사례: 100점이어도 +32% 지속 — 점수가 높아도 주가가 오르는 건
    오른다고 판단, 참고용 note 로만 남김). 다만 상폐·사기성 공시처럼 '차단' 등급과, 펌프 위험 신호 개수는 그대로 막는다."""
    prof = ctx.fund.profile(sym, price, ctx.trade_date) if ctx.fund else None
    if prof is not None:
        note = f"희석 {prof.score:.0f}점" + (f" [{', '.join(prof.recent_positive)}]" if prof.recent_positive else "")
    else:
        filings = [ed.Filing(f["form"], datetime.fromisoformat(f["accepted"]).date(), "", "", f["items"] or "")
                   for f in ctx.mv.filings_for(sym, 120, ctx.now)]
        rep = ed.evaluate(filings, ctx.trade_date)
        if rep.blocked:
            return "희석/상폐 공시: " + "; ".join(r for r in rep.reasons if r.startswith("차단")), ""
        note = "희석 프로필 없음(SEC_USER_AGENT 미설정)"
    if ctx.fund:
        flags = ctx.fund.flags(sym, ctx.trade_date, has_catalyst)
        if len(flags) > max_flags:
            return "펌프 위험 신호: " + ", ".join(flags), note
    return None, note


class Strategy:
    name = ""
    SESSIONS = {DAY}   # 이 세션에서만 신규 매수 (대부분 '데이마켓에 사서 그날 밤 판다' 구조라 데이마켓만)
    KEEP_OVERNIGHT = False   # True 면 매일 아침 전량 청산(flatten_kst)·진입 차단(entry_cutoff_kst) 대상에서 제외

    def __init__(self, params: dict):
        self.p = params

    def scan(self, ctx: Ctx) -> list[Plan]:
        raise NotImplementedError

    def _reject(self, sym, why, price=0.0) -> Plan:
        return Plan(self.name, sym, False, why, price=price)

    def _plan(self, ctx: Ctx, sym: str, price: float, reason: str, score: float, sell_from: datetime,
             context: dict | None = None) -> Plan:
        p = self.p
        deadline = ctx.regular_open + timedelta(minutes=p.get("exit_after_open_minutes",
                                                               ctx.tcfg.forced_exit_minutes))
        return Plan(self.name, sym, True, reason, score=score, price=price,
                    stop=price * (1 - p["stop_loss_pct"] / 100),
                    target=price * (1 + p["take_profit_pct"] / 100),
                    sell_from=min(sell_from, deadline), deadline=deadline,
                    scale_out=p.get("scale_out_pct", 1.0), trail_pct=p.get("trail_pct", 0.0),
                    context=context or {})

    def _entry_price(self, b) -> float:
        # 스프레드가 좁으면 ask 로, 넓으면 중간가 근처 지정가 → 거기서 entry_discount_pct 만큼 더 낮게 건다
        # (체결 확률은 낮아지지만 더 싸게 산다 — 안 붙으면 entry_ttl_seconds 뒤 취소하고 다음 스캔에서 다시 본다)
        ref = b.ask if b.spread_pct <= 1.0 else min(b.ask, b.mid * 1.002)
        return ref * (1 - self.p.get("entry_discount_pct", 0.0) / 100)

    def _sell_from(self, ctx: Ctx) -> datetime:
        return ctx.regular_open - timedelta(minutes=self.p["sell_before_open_minutes"])

    def _since_prev_close(self, ctx: Ctx) -> datetime:
        prev = ctx.mv.prev_trade_date(ctx.trade_date)
        reg = ctx.cal.bounds(prev, REGULAR) if prev else None
        return reg[1] if reg else ctx.now - timedelta(hours=18)


class RunnerOvernight(Strategy):
    """러너 오버나이트 (11/19 조건표): 데이마켓. 필수 = 전일 +25%↑ · 종가가 고점 −5% 이내 · 애프터 오퍼링 없음.
    점수(2개 중 1개) = 공매도 비율 낮음 · 스프레드 3% 이하. 청산: 절반 +8%(나머지 추적) / −20% / 정규장 개장 30분.
    (표에 없는 기존 안전장치 — 거래 회전·데이마켓 등락 범위·증자 필터 — 는 그대로 둠)"""
    name = "runner_overnight"

    def scan(self, ctx: Ctx) -> list[Plan]:
        prev = ctx.mv.prev_trade_date(ctx.trade_date)
        if not prev:
            return []
        out = []
        for r in ctx.mv.runners(prev, self.p["min_runner_pct"]):
            sym = r["symbol"]
            if sym in ctx.held or r["change_pct"] < self.p["min_runner_pct"]:
                continue
            if r.get("unverified"):
                out.append(self._reject(sym, "전날 마감 위치·거래량 확인 불가 (수집기 기록 없음)"))
                continue
            hi, cl = r.get("high"), r.get("close")
            if hi and cl:                                         # 11/19 조건표: 종가가 고점 −5% 이내
                if cl < hi * (1 - self.p.get("max_close_from_high_pct", 5.0) / 100):
                    out.append(self._reject(sym, f"전날 +{r['change_pct']:.0f}%였지만 종가가 고점보다 {(1 - cl / hi) * 100:.0f}% 아래"))
                    continue
            elif r.get("close_loc") is not None and r["close_loc"] < self.p["min_close_loc"]:
                out.append(self._reject(sym, f"전날 +{r['change_pct']:.0f}%였지만 고가 대비 밀려 마감"))
                continue
            sh = ctx.fund.shares(sym, ctx.trade_date) if ctx.fund else None
            rot = r["volume"] / sh if sh and r.get("volume") else None
            if rot is not None and rot < self.p["min_rotation"]:
                out.append(self._reject(sym, f"거래 회전 {rot:.2f}회 (약함)"))
                continue
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, bad, b.last))
                continue
            chg = (b.mid / r["close"] - 1) * 100
            if not (self.p["min_day_change_pct"] <= chg <= self.p["max_day_change_pct"]):
                out.append(self._reject(sym, f"데이마켓 {chg:+.1f}% (전날 종가 대비, 범위 밖)", b.mid))
                continue
            recent = ctx.mv.filings_for(sym, 2, ctx.now)
            if any(events_of(f) & FINANCING_WORDS for f in recent):
                out.append(self._reject(sym, "급등 후 증자 공시 나옴", b.mid))
                continue
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=bool(recent))
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            sr, sr5 = ctx.mv.short_ratio(sym, prev)
            low_short = sr is None or (sr < self.p["max_short_ratio"] and not (sr5 and sr / sr5 >= self.p["max_short_surge"]))
            from .rules7 import pass_score
            ok, txt = pass_score({"공매도 낮음": low_short, f"스프레드 {b.spread_pct:.1f}%": b.spread_pct <= self.p.get("max_spread_pct", 3.0)},
                                 self.p.get("score_need", 1))
            if not ok:
                out.append(self._reject(sym, f"전날 +{r['change_pct']:.0f}%, 점수 부족 {txt} (공매도 {sr if sr is not None else '-'})", b.mid))
                continue
            out.append(self._plan(ctx, sym, self._entry_price(b),
                                  f"전날 +{r['change_pct']:.0f}%" + (f", 회전 {rot:.1f}회" if rot else "") + f" · {txt}"
                                  + f", 데이마켓 {chg:+.1f}%",
                                  score=r["change_pct"] / 10 + (rot or 0), sell_from=self._sell_from(ctx),
                                  context={"prev_change_pct": r["change_pct"], "prev_close_loc": r.get("close_loc"),
                                          "rotation": rot, "day_change_pct": chg, "ask": b.ask, "bid": b.bid,
                                          "spread_pct": b.spread_pct, "ask_size": b.ask_size,
                                          "short_ratio": sr, "short_ratio_5d": sr5, "dilution_note": note,
                                          "has_recent_catalyst": bool(recent)}))
        return out


class DilutionCatalyst(Strategy):
    name = "dilution_catalyst"

    def scan(self, ctx: Ctx) -> list[Plan]:
        out, seen = [], set()
        for f in ctx.mv.filings_since(self._since_prev_close(ctx)):
            sym, events = f["symbol"], events_of(f)
            hits = events & POSITIVE_DILUTION
            if not sym or sym in ctx.held or sym in seen or not hits:
                continue
            seen.add(sym)
            if events & FINANCING_WORDS:
                out.append(self._reject(sym, "호재와 증자 문구가 같이 있음 (확인 필요)"))
                continue
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, bad, b.last))
                continue
            pc = ctx.mv.prev_close(sym, ctx.trade_date)
            run = (b.ask / pc - 1) * 100 if pc else 0.0
            if run > self.p["max_runup_pct"]:
                out.append(self._reject(sym, f"이미 {run:+.1f}% 반영", b.ask))
                continue
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=True)
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            out.append(self._plan(ctx, sym, self._entry_price(b),
                                  f"{', '.join(LABEL[h] for h in sorted(hits))} "
                                  f"({SESSION_KO.get(f['session'], f['session'])} 공개), 반영 {run:+.1f}%",
                                  score=20 + (10 if "ATM_TERMINATED" in hits else 0) - run,
                                  sell_from=self._sell_from(ctx),
                                  context={"filing_events": sorted(hits), "filing_session": f["session"],
                                          "prev_close": pc, "runup_pct": run, "ask": b.ask, "bid": b.bid,
                                          "spread_pct": b.spread_pct, "dilution_note": note}))
        return out


class DayIgnition(Strategy):
    name = "day_ignition"

    def scan(self, ctx: Ctx) -> list[Plan]:
        catalysts: dict[str, str] = {}
        for f in ctx.mv.filings_since(self._since_prev_close(ctx)):
            ev = events_of(f)
            if not f["symbol"] or ev & FINANCING_WORDS:
                continue
            if f["form"] == "4" and (f["insider_buy_usd"] or 0) >= self.p["min_insider_usd"]:
                catalysts[f["symbol"]] = "내부자 장내매수"
            elif ev & POSITIVE_NEWS and not (f.get("direction") or 0) < 0:
                catalysts[f["symbol"]] = "호재 보도자료" if f["form"] == "NEWS" else "호재 공시"
        for sym in ctx.mv.toss_hot(ctx.trade_date):
            catalysts.setdefault(sym, "토스 거래대금 상위")
        out = []
        for sym, cat in catalysts.items():
            if sym in ctx.held:
                continue
            pc = ctx.mv.prev_close(sym, ctx.trade_date)
            path = [p for _, p in ctx.mv.session_path(sym, ctx.trade_date, DAY)]
            if not pc or len(path) < 5:
                continue
            last, hi = path[-1], max(path)
            move = (last / pc - 1) * 100
            if move < self.p["min_move_pct"]:
                continue
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, bad, last))
                continue
            news = cat != "토스 거래대금 상위"     # 공시·보도자료 촉매 여부
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=news)
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            out.append(self._plan(ctx, sym, self._entry_price(b), f"{cat}, 데이마켓 {move:+.1f}%",
                                  score=move + (10 if news else 0), sell_from=self._sell_from(ctx),
                                  context={"catalyst": cat, "prev_close": pc, "day_high": hi, "move_pct": move,
                                          "ask": b.ask, "bid": b.bid, "spread_pct": b.spread_pct,
                                          "dilution_note": note, "has_news_catalyst": news}))
        return out


class DayDip(Strategy):
    name = "day_dip"

    def scan(self, ctx: Ctx) -> list[Plan]:
        latest = ctx.mv.latest_prices(ctx.trade_date, DAY)
        out = []
        for sym, last in latest.items():
            if sym in ctx.held or not last:
                continue
            pc = ctx.mv.prev_close(sym, ctx.trade_date, allow_api=False)   # 유니버스 전체 → API 호출 없이
            if not pc:
                continue
            drop = (last / pc - 1) * 100
            if drop > -self.p["dip_pct"]:
                continue
            if ctx.mv.filings_for(sym, self.p["no_news_days"], ctx.now):
                out.append(self._reject(sym, f"{drop:.1f}% 급락이지만 최근 공시 있음", last))
                continue
            path = [p for _, p in ctx.mv.session_path(sym, ctx.trade_date, DAY)]
            n = self.p["stall_minutes"]
            if len(path) < n * 2 or min(path[-n:]) < min(path[:-n]):
                out.append(self._reject(sym, f"{drop:.1f}% 급락, 아직 저점 갱신 중", last))
                continue
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, bad, last))
                continue
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=False, max_flags=3)
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            price = min(b.ask, b.bid * 1.003)
            pre = ctx.bound(PRE)
            plan = self._plan(ctx, sym, price, f"공시 없이 {drop:.1f}% 급락 후 하락 멈춤", -drop,
                              sell_from=pre[0] if pre else ctx.regular_open)
            plan.target = price + (pc - price) * self.p["retrace"]
            plan.deadline = min(plan.deadline, ctx.regular_open)
            plan.sell_from = min(plan.sell_from, plan.deadline)
            out.append(plan)
        return out


class RegularMomentum(Strategy):
    """정규장 중에 새로 생기는 호재·수급으로 사는 유일한 '장중 전용' 전략. 나머지는 전부 데이마켓에 사서
    그날 밤·개장 직후 파는 구조라 정규장이 열려 있는 동안은 신규 매수를 안 한다 — 정규장 중에 새로 터지는
    공시·내부자 매수·실시간 수급을 그냥 흘려보내고 있었다. day_ignition 과 같은 뼈대지만 기준 세션이 DAY가
    아니라 REGULAR (오늘 정규장 시작 이후 공시만, 오늘 정규장 가격 경로만 본다). 숫자 전부 백테스트 전 초안."""
    name = "regular_momentum"
    SESSIONS = {REGULAR}

    def scan(self, ctx: Ctx) -> list[Plan]:
        reg_open, _ = ctx.bound(REGULAR)
        catalysts: dict[str, str] = {}
        for f in ctx.mv.filings_since(reg_open):
            ev = events_of(f)
            if not f["symbol"] or ev & FINANCING_WORDS:
                continue
            if f["form"] == "4" and (f["insider_buy_usd"] or 0) >= self.p["min_insider_usd"]:
                catalysts[f["symbol"]] = "내부자 장내매수"
            elif ev & POSITIVE_NEWS and not (f.get("direction") or 0) < 0:
                catalysts[f["symbol"]] = "호재 보도자료" if f["form"] == "NEWS" else "호재 공시"
        for ev in ctx.mv.recent_flow(ctx.now - timedelta(minutes=self.p["signal_window_minutes"])):
            catalysts.setdefault(ev["symbol"], f"수급 신호({ev['kind']})")
        out = []
        for sym, cat in catalysts.items():
            if sym in ctx.held:
                continue
            pc = ctx.mv.prev_close(sym, ctx.trade_date)
            path = [p for _, p in ctx.mv.session_path(sym, ctx.trade_date, REGULAR)]
            if not pc or len(path) < 3:
                continue
            last, hi = path[-1], max(path)
            move = (last / pc - 1) * 100
            if move < self.p["min_move_pct"]:
                continue
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, bad, last))
                continue
            chased = chase_guard(sym, b.mid, ctx)
            if chased:
                out.append(self._reject(sym, f"{cat}, {chased}", b.mid))
                continue
            news = "수급 신호" not in cat
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=news)
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            price = self._entry_price(b)
            # 정규장 끝(애프터 시작)이라고 거기서 끊지 않는다 — 다음 데이마켓 시작 직전까지는 들고 갈 수 있게.
            deadline = min(ctx.now + timedelta(minutes=self.p["max_hold_minutes"]), next_day_open(ctx.now))
            out.append(Plan(self.name, sym, True, f"{cat}, 정규장 중 {move:+.1f}%", score=move, price=price,
                            stop=price * (1 - self.p["stop_loss_pct"] / 100),
                            target=price * (1 + self.p["take_profit_pct"] / 100),
                            sell_from=deadline, deadline=deadline, scale_out=1.0, trail_pct=0.0,
                            context={"catalyst": cat, "prev_close": pc, "day_high": hi, "move_pct": move,
                                    "ask": b.ask, "bid": b.bid, "spread_pct": b.spread_pct,
                                    "dilution_note": note, "has_news_catalyst": news}))
        return out


class Scalp(Strategy):
    """깔짝깔짝 단타: 실시간 수급(거래 터짐·애프터 누적·바닥 재반등·+20% 돌파) 신호가 뜨면 세션 상관없이 바로 들어가서
    목표가 닿으면 바로 턴다. runner_overnight 류처럼 '밤새 들고 다음 세션에 판다'가 아니라 그 자리에서 짧게 먹고 나옴
    — 목표가 도달 시 익절은 _exit_reason() 의 익절 체크가 세션·시간 상관없이 항상 먹혀서 별도 처리가 필요 없다.
    sell_from 은 deadline 과 같게 둔다 (지금으로 두면 '매도 구간' 체크가 사자마자 바로 먹혀서 들고 있지도 못하고 팔림)."""
    name = "scalp"
    SESSIONS = {DAY, PRE, REGULAR, AFTER}

    def scan(self, ctx: Ctx) -> list[Plan]:
        since = ctx.now - timedelta(minutes=self.p.get("signal_window_minutes", 3))
        out, seen = [], set()
        for ev in ctx.mv.recent_flow(since):
            sym = ev["symbol"]
            if sym in ctx.held or sym in seen:
                continue
            seen.add(sym)
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, f"{ev['kind']} 신호, {bad}", 0))
                continue
            cap = self.p.get("max_spread_pct")
            if cap and b.spread_pct > cap:                       # 11/19 조건표: 스프레드 2.5% 이하
                out.append(self._reject(sym, f"{ev['kind']} 신호, 스프레드 {b.spread_pct:.1f}% (상한 {cap:g}%)", b.mid))
                continue
            chased = chase_guard(sym, b.mid, ctx)
            if chased:
                out.append(self._reject(sym, f"{ev['kind']} 신호, {chased}", b.mid))
                continue
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=True)
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            price = self._entry_price(b)
            # 애프터마켓 중이라고 거기서 끊지 않는다 — max_hold_minutes 가 세션을 넘겨도 다음 데이마켓 시작 직전까지만 캡.
            deadline = min(ctx.now + timedelta(minutes=self.p["max_hold_minutes"]), next_day_open(ctx.now))
            out.append(Plan(self.name, sym, True, flow_reason(ev.get("kind"), ev.get("text"), ev.get("chg"), dc=day_context(sym, ctx), price=b.mid),
                            score=abs(ev.get("chg") or 0), price=price,
                            stop=price * (1 - self.p["stop_loss_pct"] / 100),
                            target=price * (1 + self.p["take_profit_pct"] / 100),
                            sell_from=deadline, deadline=deadline,
                            scale_out=self.p.get("scale_out_pct", 1.0), trail_pct=self.p.get("trail_pct", 0.0),
                            context={"flow_kind": ev["kind"], "flow_text": ev["text"], "flow_chg": ev.get("chg"),
                                    "ask": b.ask, "bid": b.bid, "spread_pct": b.spread_pct, "dilution_note": note}))
        return out


class SteadyTrend(Strategy):
    """scalp 과 같은 '세션 상관없이 바로 들어간다' 류지만, 반응하는 신호와 들고 가는 호흡이 다르다 — scalp 은
    거래 터짐처럼 순간적으로 터지는 신호에 바로 반응해 짧게 먹고 나오고, 여기는 poll_steady_flow 가 잡는
    '매집'(한 번에 안 터지고 꾸준히 붙는 수급) 신호에 반응해서 목표가·손절가 안 걸리면 다음 데이마켓 시작
    직전까지(=세션 안 가리고 그날 하루 전체) 들고 간다. 숫자 전부 백테스트 전 초안."""
    name = "steady_trend"
    SESSIONS = {DAY, PRE, REGULAR, AFTER}

    def scan(self, ctx: Ctx) -> list[Plan]:
        since = ctx.now - timedelta(minutes=self.p.get("signal_window_minutes", 30))
        out, seen = [], set()
        for ev in ctx.mv.recent_flow(since, kinds=("steady",)):
            sym = ev["symbol"]
            if sym in ctx.held or sym in seen:
                continue
            seen.add(sym)
            b, bad = quote_check(sym, ctx)
            if bad:
                out.append(self._reject(sym, f"{ev['kind']} 신호, {bad}", 0))
                continue
            chased = chase_guard(sym, b.mid, ctx)
            if chased:
                out.append(self._reject(sym, f"{ev['kind']} 신호, {chased}", b.mid))
                continue
            why, note = dilution_gate(sym, b.mid, ctx, has_catalyst=True)
            if why:
                out.append(self._reject(sym, why, b.mid))
                continue
            price = self._entry_price(b)
            deadline = next_day_open(ctx.now)
            out.append(Plan(self.name, sym, True, flow_reason("steady", ev.get("text"), ev.get("chg"), "매집 매수", dc=day_context(sym, ctx), price=b.mid),
                            score=abs(ev.get("chg") or 0), price=price,
                            stop=price * (1 - self.p["stop_loss_pct"] / 100),
                            target=price * (1 + self.p["take_profit_pct"] / 100),
                            sell_from=deadline, deadline=deadline, scale_out=1.0, trail_pct=0.0,
                            context={"flow_kind": ev["kind"], "flow_text": ev["text"], "flow_chg": ev.get("chg"),
                                    "ask": b.ask, "bid": b.bid, "spread_pct": b.spread_pct, "dilution_note": note}))
        return out


ALL = {cls.name: cls for cls in (RunnerOvernight, DilutionCatalyst, DayIgnition, DayDip, RegularMomentum, Scalp,
                                 SteadyTrend)}

from .setups import ALL as SETUP_ALL   # noqa: E402  (setups 가 이 모듈의 Strategy·Plan 을 쓰므로 뒤에서 합친다)

ALL.update(SETUP_ALL)

from .groups import Pullback, Rebound, Surge   # noqa: E402  (setups 를 합친 뒤 마지막에)

ALL.update({cls.name: cls for cls in (Pullback, Rebound, Surge)})

from .sessionpop import SessionPop   # noqa: E402
from .dayhandoff import DayHandoff   # noqa: E402
from .afterdip import AfterDip   # noqa: E402

ALL[SessionPop.name] = SessionPop
ALL[DayHandoff.name] = DayHandoff
ALL[AfterDip.name] = AfterDip

from .wave2 import Wave2B1   # noqa: E402

ALL[Wave2B1.name] = Wave2B1

from .alertlimit import AlertLimit   # noqa: E402

ALL[AlertLimit.name] = AlertLimit

from .deeplimit import DeepLimit  # noqa: E402

ALL[DeepLimit.name] = DeepLimit
STRATEGY_KO[DeepLimit.name] = "D1 깊은 눌림 지정가"
STRATEGY_GROUP[next(iter(STRATEGY_GROUP))].append(DeepLimit.name)
GROUP_OF[DeepLimit.name] = next(iter(STRATEGY_GROUP))

from .modelpick import ModelPick  # noqa: E402

ALL[ModelPick.name] = ModelPick
STRATEGY_KO[ModelPick.name] = "M1 데이마켓"
STRATEGY_GROUP[next(iter(STRATEGY_GROUP))].append(ModelPick.name)
GROUP_OF[ModelPick.name] = next(iter(STRATEGY_GROUP))

from .breakoutmimic import BreakoutMimic  # noqa: E402

ALL[BreakoutMimic.name] = BreakoutMimic
STRATEGY_KO[BreakoutMimic.name] = "B1 고점 돌파(외부 재현)"
STRATEGY_GROUP[next(iter(STRATEGY_GROUP))].append(BreakoutMimic.name)
GROUP_OF[BreakoutMimic.name] = next(iter(STRATEGY_GROUP))

from .rules7 import CatalystPullback   # noqa: E402

ALL[CatalystPullback.name] = CatalystPullback

from .rules7 import (PremarketTurnoverBreakout, OpenVWAPHold, OvernightNoDilutionHold,
                     OfferingSupportBounce, ThemeChain)   # noqa: E402

for _cls in (PremarketTurnoverBreakout, OpenVWAPHold, OvernightNoDilutionHold,
             OfferingSupportBounce, ThemeChain):
    ALL[_cls.name] = _cls
