"""B1 고점 돌파 (모의 매매, 외부 신호 재현): A1(우리 알림 전체에 적용하는 공통 재현)과는 신호도 매수·매도 조건도 엄연히 다른 전용 전략.

신호 = 수집기 `precursor.breakout_signal`(오늘 새 고점 분봉 + 직전 15분 급등 + 5분 거래대금 급증 + 시총 $30M↑) 전용
(vsignals B1 ORDER 행, `Collector._b1_order`). 그 신호가 뜨면 신호가보다 dip% 아래에 지정가, minutes 분 안 안 닿으면 취소.
체결되면 익절 +30% · 손절 −30% · hold_hours(2시간) 뒤 **무조건** 정리한다 — A1·D1·M1(SWING, 보유기한 강제청산 없음)과 달리
이 전략은 SWING 이 아니다: 그 봇의 실제 규칙이 2시간 기한을 그대로 강제 청산하기 때문에 (연구 §3 '보유 시간 끝 19건 −1.1%')
똑같이 둔다. 근거: research/REPORT_타봇_신호_분석_1116.md §2~3·7·10-2.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..sessions import AFTER, DAY, PRE, REGULAR
from . import flowscore
from .strategies import Ctx, Plan, Strategy


class BreakoutMimic(Strategy):
    name = "breakout_mimic"
    PAPER_ONLY = True
    SESSIONS = {DAY, PRE, REGULAR, AFTER}
    KEEP_OVERNIGHT = False
    journal = None             # trader 가 붙여 준다 (같은 종목 하루 한 번)

    def _done(self, sym: str, trade_date: str) -> bool:
        j = self.journal
        if j is None:
            return False
        try:
            return bool(j.q("SELECT 1 FROM trades WHERE strategy=? AND symbol=? AND trade_date=? LIMIT 1",
                            (self.name, sym, trade_date)))
        except Exception:
            return False

    def scan(self, ctx: Ctx) -> list[Plan]:
        p = self.p
        sess = getattr(ctx, "session", None)
        if sess is not None and sess not in set(p.get("sessions", ["DAY", "PRE", "REGULAR", "AFTER"])):
            return []
        ttl = timedelta(seconds=p.get("entry_ttl_seconds", 180))
        since = (ctx.now - ttl).astimezone(timezone.utc).isoformat(timespec="seconds")
        rows = ctx.mv.q("SELECT symbol, entry, opened, reason, last FROM vsignals WHERE strat='B1' AND status='ORDER' "
                        "AND opened >= ? AND opened <= ? ORDER BY opened", (since, ctx.mv._asof()))
        out = []
        for sym, limit, opened, reason, signal_price in rows:
            if not limit or sym in ctx.held or self._done(sym, ctx.trade_date.isoformat()):
                continue
            if not (p.get("min_price", 0) <= limit <= p.get("max_price", 1e9)):
                continue
            deadline = datetime.fromisoformat(opened) + ttl + timedelta(hours=p.get("hold_hours", 2))
            fm = flowscore.metrics(ctx.mv.q, sym, opened)
            min_dv3 = p.get("min_dv3", 0)
            if min_dv3 and fm and fm.get("dv3", 0) < min_dv3:
                continue                       # 거래가 거의 없으면 호가 하나 튀어도 그대로 체결·손절돼 버린다 (11/30 INEO)
            out.append(Plan(self.name, sym, True, f"B1 고점 돌파(외부 신호 재현): {reason}",
                            score=float(flowscore.score(fm) or 0), price=limit,
                            stop=limit * (1 - p["stop_loss_pct"] / 100),
                            target=limit * (1 + p["take_profit_pct"] / 100),
                            sell_from=deadline, deadline=deadline,
                            context={"alert_opened": opened, "limit": limit, "signal_price": signal_price,
                                     "alert_kind": "breakout", "entry_rule": "limit",
                                     "flow_text": flowscore.text(fm), "flow": fm}))
        return out
