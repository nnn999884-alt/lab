"""D1 깊은 눌림 (모의 매매): 다른 모의 전략과 똑같이 취급한다 — 신호가 뜨면 그때 호가로 지정가 매수(3분), 체결은 모의 거래소가 정한다.

신호 = 수집기 가상 전략 D1 이 '그날 첫 +5% 신호 뒤 고점에서 −30% 까지 내려왔다' 고 표시한 것 (vsignals D1 OPEN 행, 최근 3분).
그 신호가 뜨면 **지금 호가**(매도호가)로 사려고 한다. 이미 많이 반등해서 호가가 신호 가격보다 `max_chase_pct` 넘게 높으면 사지 않는다.
체결되면 익절 +30% · 손절 −10% · 2시간 뒤 정리 (`hold_hours`). 근거: vstrat.STRATEGIES["D1"] 주석.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import flowscore
from .alertlimit import AlertLimit
from .strategies import Ctx, Plan


class DeepLimit(AlertLimit):
    name = "deep_limit"

    def scan(self, ctx: Ctx) -> list[Plan]:
        p = self.p
        sess = getattr(ctx, "session", None)
        if sess is not None and sess not in set(p.get("sessions", ["DAY", "PRE", "REGULAR", "AFTER"])):
            return []
        ttl = timedelta(seconds=p.get("entry_ttl_seconds", 180))
        since = (ctx.now - ttl).astimezone(timezone.utc).isoformat(timespec="seconds")
        rows = ctx.mv.q("SELECT symbol, entry, opened, reason, last FROM vsignals WHERE strat='D1' AND status='OPEN' "
                        "AND opened >= ? AND opened <= ? ORDER BY opened", (since, ctx.mv._asof()))
        out = []
        for sym, level, opened, reason, signal_price in rows:
            if not level or sym in ctx.held or self._done(sym, ctx.trade_date.isoformat()):
                continue
            try:
                book = ctx.mv.book(sym)
            except Exception:
                book = None
            if not (book and book.has_quote and book.ask > 0):
                continue
            price = book.ask
            if not (p.get("min_price", 0) <= price <= p.get("max_price", 1e9)):
                continue
            if price > level * (1 + p.get("max_chase_pct", 10.0) / 100):
                continue                                           # 이미 많이 반등 — 신호 가격에서 너무 멀다
            deadline = datetime.fromisoformat(opened) + ttl + timedelta(hours=p.get("hold_hours", 2))
            fm = flowscore.metrics(ctx.mv.q, sym, opened)
            min_dv3 = p.get("min_dv3", 0)
            if min_dv3 and fm and fm.get("dv3", 0) < min_dv3:
                continue                       # 거래가 거의 없으면 호가 하나 튀어도 그대로 체결·손절돼 버린다 (11/30 INEO)
            out.append(Plan(self.name, sym, True, f"D1 깊은 눌림(고점 −30% 도달): {reason}", score=float(flowscore.score(fm) or 0),
                            price=price, stop=price * (1 - p["stop_loss_pct"] / 100),
                            target=price * (1 + p["take_profit_pct"] / 100),
                            sell_from=deadline, deadline=deadline,
                            context={"alert_opened": opened, "level": level, "signal_price": signal_price,
                                     "alert_kind": "deep_pullback", "entry_rule": "limit",
                                     "flow_text": flowscore.text(fm), "flow": fm}))
        return out
