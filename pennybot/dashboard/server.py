"""로컬 대시보드 서버 (python -m pennybot dashboard → http://127.0.0.1:8050).

표준 라이브러리만 쓴다. state/trading.db(매매 기록)와 state/market.db(수집 데이터)를 읽기 전용으로 열고,
제어 버튼(킬스위치·전량 청산·전략 켜기/끄기)은 state/control.json 에만 쓴다.
토스 API 는 부르지 않는다 (토큰·호출 한도를 봇과 나눠 쓰지 않도록).

127.0.0.1 에만 열리고, 제어 요청은 같은 출처(Origin)에서 온 것만 받는다.
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..collector.store import ro_uri
from ..sessions import SESSIONS, SessionCalendar
from ..trading.control import Control

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


def _live_order_supported() -> bool:
    """LS 연결은 시세 전용이므로 LS 시세 모드에서 실거래 전환을 허용하지 않는다."""
    return not (os.getenv("LS_APP_KEY") and os.getenv("LS_APP_SECRET")
                and os.getenv("PENNYBOT_DATA_SOURCE", "").lower() != "toss")

# 2026-11-05: 급등 후보(/api/precursor)는 한 번 계산에 1초 남짓인데 화면마다 3초씩 요청해 처리 중 스레드가
# 540개까지 쌓이고 메모리 4GB 에서 멈췄다 → 같은 주소 요청은 TTL 초 동안 결과를 같이 쓰고, 계산 중이면 기다렸다 받는다.
SHARED_TTL = {"/api/precursor": 2.5, "/api/condscan": 10, "/api/chart30": 30, "/api/bigruns": 60, "/api/research": 30,
              "/api/runners": 30, "/api/detections": 5, "/api/symbol": 3, "/api/symbol_extra": 10, "/api/dna": 3,
              # 2026-11-18: 홈이 3초마다 부르는 것들 — 캐시가 없으면 화면마다 따로 계산 (collector 는 3~4초, 처음엔 18초 걸리기도)
              "/api/vsignals": 3, "/api/events": 3, "/api/signal_reasons": 10, "/api/briefing": 30, "/api/collector": 30,
              "/api/signals": 3}
STALE_MAX = 600.0                 # 이 시간(초) 안의 오래된 값은 기다리지 않고 바로 주고, 새 값은 뒤에서 계산한다 (stale-while-revalidate)
_shared_lock = threading.Lock()
_shared_val: dict = {}            # key → (시각, 결과)
_shared_key_locks: dict = {}


_shared_busy: set = set()          # 뒤에서 새로 계산 중인 key


def _shared(key: str, ttl: float, fn):
    """같은 주소 요청은 TTL 초 동안 결과를 같이 쓴다. TTL 이 지나도 STALE_MAX 안이면 **기다리지 않고 지난 값을 바로 주고**
    새 값은 뒤 스레드에서 계산한다 (11/18: 계산이 끝날 때까지 기다리던 화면이 3초 갱신 때마다 멈췄다)."""
    import time
    with _shared_lock:
        hit = _shared_val.get(key)
        age = time.monotonic() - hit[0] if hit else None
        if hit and age < ttl:
            return hit[1]
        kl = _shared_key_locks.setdefault(key, threading.Lock())
        if hit and age < STALE_MAX:
            if key not in _shared_busy:
                _shared_busy.add(key)

                def _bg():
                    try:
                        with kl:
                            val = fn()
                            with _shared_lock:
                                _shared_val[key] = (time.monotonic(), val)
                    except Exception:
                        log.debug("뒤에서 갱신 실패 %s", key, exc_info=True)
                    finally:
                        with _shared_lock:
                            _shared_busy.discard(key)
                threading.Thread(target=_bg, name="swr", daemon=True).start()
            return hit[1]
    with kl:                                      # 처음(지난 값 없음): 같은 key 는 한 번에 하나만 계산
        with _shared_lock:
            hit = _shared_val.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        val = fn()
        with _shared_lock:
            if len(_shared_val) > 300:            # 종목별 주소가 쌓이지 않게
                _shared_val.clear()
            _shared_val[key] = (time.monotonic(), val)
        return val


class Data:
    def __init__(self, cfg):
        self.cfg = cfg
        self.trading_db = cfg.trading.db_path
        self.market_db = cfg.collector.db_path
        self.control = Control(cfg.state_dir)
        self.cal = SessionCalendar()      # 봇 하트비트가 없을 때만 쓰는 근사 캘린더
        try:
            raw = json.loads((Path(cfg.state_dir) / "dashboard_view.json").read_text(encoding="utf-8"))["since"]
            self.view_since = datetime.fromisoformat(raw).astimezone(timezone.utc).isoformat(timespec="seconds")
        except (OSError, ValueError, KeyError, TypeError):
            self.view_since = None

    def _q(self, db: str, sql: str, args=()) -> list[dict]:
        if not Path(db).exists():
            return []
        con = sqlite3.connect(ro_uri(db), uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        except sqlite3.OperationalError:
            return []
        finally:
            con.close()

    def t(self, sql, args=()):
        return self._q(self.trading_db, sql, args)

    def m(self, sql, args=()):
        return self._q(self.market_db, sql, args)

    # ---------- 개요 ----------
    def overview(self) -> dict:
        now = datetime.now(timezone.utc)
        hb = {r["component"]: r for r in self.t("SELECT * FROM heartbeat")}
        trader = hb.get("trader")
        info = json.loads(trader["info"]) if trader else {}
        age = (now - datetime.fromisoformat(trader["ts"])).total_seconds() if trader else None
        trade_date, session = self.cal.classify(now)
        if age is not None and age < 120 and info.get("session"):
            session, trade_date = info["session"], info.get("trade_date")
        # 11/09: MAX(ts) 를 테이블 전체로 구하면 2초 (ts 인덱스 없음) — 화면마다 3초씩 불러 대시보드가 밀림.
        # 최근 거래일만 보고(0.3초) 15초 캐시.
        lp = getattr(self, "_lp", None)
        if lp and time.monotonic() - lp[0] < 15:
            last_price = lp[1]
        else:
            last_price = self.m("SELECT MAX(ts) AS ts FROM prices WHERE trade_date=(SELECT MAX(trade_date) FROM prices)")
            self._lp = (time.monotonic(), last_price)
        eq = self.t("SELECT * FROM equity ORDER BY ts DESC LIMIT 1")
        shown_eq = dict(eq[0]) if eq else None
        if shown_eq and self.view_since:
            kst_day = now.astimezone(timezone(timedelta(hours=9))).replace(hour=0, minute=0, second=0, microsecond=0)
            start = max(self.view_since, kst_day.astimezone(timezone.utc).isoformat(timespec="seconds"))
            active = [name for name, p in self.cfg.trading.strategies.items() if p.get("enabled")]
            if active:
                slots = ",".join("?" for _ in active)
                pnl = self.t(f"SELECT COALESCE(SUM(pnl), 0) AS pnl FROM trades WHERE status='CLOSED' "
                             f"AND exit_ts>=? AND strategy IN ({slots})", (start, *active))
                shown_eq["day_pnl"] = (pnl[0]["pnl"] if pnl else 0) or 0.0
            else:
                shown_eq["day_pnl"] = 0.0
        ctl = self.control.load()
        runtime_limits = ctl.get("limits") or {}
        effective_limits = {
            "max_open_positions": runtime_limits.get("max_open_positions", self.cfg.trading.max_open_positions),
            "strategy_max_positions": runtime_limits.get("strategy_max_positions", {}),
            "cash_per_trade_pct": runtime_limits.get("cash_per_trade_pct"),
            "max_position_pct": runtime_limits.get("max_position_pct", self.cfg.trading.max_position_pct * 100),
            "max_position_usd": runtime_limits.get("max_position_usd", self.cfg.trading.max_position_usd),
            "risk_per_trade_pct": runtime_limits.get("risk_per_trade_pct", self.cfg.trading.risk_per_trade_pct * 100),
        }
        nxt = self.cal.next_change(now)
        return {
            "now": now.isoformat(timespec="seconds"),
            "session": session, "trade_date": str(trade_date) if trade_date else None,
            "next_change": nxt.isoformat() if nxt else None,
            "mode": info.get("mode") or self.cfg.mode,
            "live_supported": _live_order_supported(),
            "account_source": "로컬 모의계좌" if (info.get("mode") or self.cfg.mode) == "paper" else "토스 실계좌",
            "trader": {"ts": trader["ts"] if trader else None, "age_s": age, "info": info},
            "collector": {"last_price_ts": last_price[0]["ts"] if last_price else None},
            "kill": ctl["kill"], "flatten": ctl["flatten"], "blocked_symbols": ctl["blocked_symbols"],
            "limits": effective_limits,
            "equity": shown_eq,
            "view_since": self.view_since,
            "open_trades": self.t("SELECT COUNT(*) AS n FROM trades WHERE status IN ('PENDING','OPEN','EXITING')")
            [0]["n"] if Path(self.trading_db).exists() else 0,
            "working_orders": info.get("working", 0),
            "mismatch": info.get("mismatch") or {},
        }

    def symbol(self, sym: str) -> dict:
        from ..brief import brief, with_filings
        return with_filings(brief(self.market_db, sym), self.dilution(), str(Path(self.cfg.state_dir) / "research.db"))

    def symbol_extra(self, sym: str) -> dict:
        """종목 상세: 급등 후보 진단·발행주식/회전율·공시·1분봉·신호·모의매매."""
        from ..precursor import DAILY_LABELS, LIVE_LABELS, PATTERN_LABELS, presurge, tier
        sym = sym.upper()
        out: dict = {"symbol": sym}
        info = self.m("SELECT shares, list_date FROM stock_info WHERE symbol=?", (sym,))
        shares = info[0]["shares"] if info else None
        out["shares"], out["list_date"] = shares, info[0]["list_date"] if info else None
        pd = self.m("SELECT d0, score, signals, metrics, close FROM precursor_daily WHERE symbol=? ORDER BY d0 DESC LIMIT 1", (sym,))
        if pd:
            r = pd[0]
            mt, sg = json.loads(r["metrics"] or "{}"), json.loads(r["signals"] or "[]")
            out["daily"] = {"d0": r["d0"], "score": r["score"], "close": r["close"], "metrics": mt,
                            "labels": [lab for k, lab in DAILY_LABELS.items() if k in sg],
                            "patterns": [lab for k, lab in PATTERN_LABELS.items() if k in sg],
                            "tier": tier(mt, shares, r["close"]),
                            "turnover_d0": (mt.get("volume") or 0) / shares * 100 if shares else None}
            lv = self.m("SELECT ts, signals, metrics, alerted FROM precursor_live WHERE d0=? AND symbol=?", (r["d0"], sym))
            if lv:
                lm = json.loads(lv[0]["metrics"] or "{}")
                out["live"] = {"ts": lv[0]["ts"], "alerted": lv[0]["alerted"], "metrics": lm,
                               "labels": [LIVE_LABELS.get(k, k) for k in json.loads(lv[0]["signals"] or "[]")],
                               "turnover_today": (lm.get("vol_today") or 0) / shares * 100 if shares else None,
                               "turnover_3m": (lm.get("vol_3m") or 0) / shares * 100 if shares else None}
        tg = self.m("SELECT d0, tags, info FROM stock_tags WHERE symbol=? ORDER BY d0 DESC LIMIT 1", (sym,))
        if tg:
            out["tags"] = {"d0": tg[0]["d0"], "tags": json.loads(tg[0]["tags"] or "[]"), "info": json.loads(tg[0]["info"] or "{}")}
        last = self.m("SELECT MAX(trade_date) AS d FROM bars_1m WHERE symbol=?", (sym,))
        if last and last[0]["d"]:
            bars = self.m("SELECT ts, open, high, low, close, volume FROM bars_1m WHERE symbol=? AND trade_date=? ORDER BY ts",
                          (sym, last[0]["d"]))
            out["intraday"] = {"date": last[0]["d"], "bars": [[b["ts"], b["open"], b["high"], b["low"], b["close"], b["volume"]] for b in bars]}
        # 오늘 흐름 (수집기 1분봉) · 60일 고점·저점 (일봉)
        if out.get("intraday") and out["intraday"]["bars"]:
            b = out["intraday"]["bars"]
            hi, lo, op, last = max(x[2] for x in b), min(x[3] for x in b), b[0][1], b[-1][4]
            vol = sum(x[5] for x in b)
            vwap = sum((x[2] + x[3] + x[4]) / 3 * x[5] for x in b) / vol if vol else None
            out["today"] = {"open": op, "high": hi, "low": lo, "last": last, "vwap": vwap, "volume": vol,
                            "dollar": sum(x[4] * x[5] for x in b),
                            "day_pos": (last - lo) / (hi - lo) * 100 if hi > lo else None,
                            "from_high": (last / hi - 1) * 100 if hi else None, "vs_open": (last / op - 1) * 100 if op else None}
        d60 = self.m("SELECT high, low FROM daily_bars WHERE symbol=? ORDER BY d DESC LIMIT 60", (sym,))
        if d60:
            out["range60"] = {"high": max(r["high"] for r in d60), "low": min(r["low"] for r in d60)}
        from .. import chartlib, overhead
        db = self.m("SELECT d, open, high, low, close, volume FROM daily_bars WHERE symbol=? ORDER BY d DESC LIMIT 90", (sym,))[::-1]
        sv = self.m("SELECT short_volume, total_volume FROM short_volume WHERE symbol=? AND total_volume > 0 ORDER BY trade_date DESC LIMIT 1", (sym,))
        out["chart"] = chartlib.analyze(db, shares, sv[0]["short_volume"] / sv[0]["total_volume"] if sv else None)
        px = (out.get("today") or {}).get("last") or (out.get("daily") or {}).get("close")
        oh = overhead.for_symbol(self.m, sym, px)
        out["overhead"] = oh
        # 참고용 손절가·목표가: 실제 들어간 포지션이 아니라 참고용.
        # 매물대 wall.lo/support.lo를 그대로 쓰면 그럴듯해 보이지만, 백테스트 결과 그 가격대에서
        # 실제로 막히는 비율이 저항 48%·지지 21%로 거의 의미가 없었다 (런너 940건, 180일).
        # 그래서 검증된 러너 오버나이트 전략의 손절·익절 % 만 쓴다.
        rp = self.cfg.trading.strategies.get("runner_overnight") or {}
        if px and rp.get("enabled") and rp.get("stop_loss_pct") is not None and rp.get("take_profit_pct") is not None:
            out["strategy_ref"] = {"name": "runner_overnight", "price": px, "basis": "pct",
                                   "stop": px * (1 - rp["stop_loss_pct"] / 100), "stop_pct": -rp["stop_loss_pct"],
                                   "target": px * (1 + rp["take_profit_pct"] / 100), "target_pct": rp["take_profit_pct"]}
        out["events"] = self.m("SELECT ts, kind, text, value FROM events WHERE symbol=? AND kind != 'filing' ORDER BY ts DESC LIMIT 30", (sym,))
        active = [name for name, p in self.cfg.trading.strategies.items() if p.get("enabled")]
        if self.view_since and active:
            slots = ",".join("?" for _ in active)
            out["paper_trades"] = self.t("""SELECT strategy AS strat, status, entry_ts AS opened, exit_ts AS closed,
                entry_price AS entry, exit_price, exit_reason, high_water AS high, entry_price AS low,
                target AS tp, stop AS sl FROM trades WHERE symbol=? AND """
                f"(status IN ('PENDING','OPEN','EXITING') OR (strategy IN ({slots}) AND exit_ts>=?)) "
                "ORDER BY id DESC LIMIT 20", (sym, *active, self.view_since))
        elif self.view_since:
            out["paper_trades"] = self.t("""SELECT strategy AS strat, status, entry_ts AS opened, exit_ts AS closed,
                entry_price AS entry, exit_price, exit_reason, high_water AS high, entry_price AS low,
                target AS tp, stop AS sl FROM trades WHERE symbol=? AND status IN ('PENDING','OPEN','EXITING')
                ORDER BY id DESC LIMIT 20""", (sym,))
        else:
            out["paper_trades"] = self.t("""SELECT strategy AS strat, status, entry_ts AS opened, exit_ts AS closed,
                entry_price AS entry, exit_price, exit_reason, high_water AS high, entry_price AS low,
                target AS tp, stop AS sl FROM trades WHERE symbol=? ORDER BY id DESC LIMIT 20""", (sym,))
        current = self.m("SELECT last FROM price_now WHERE symbol=? ORDER BY ts DESC LIMIT 1", (sym,))
        if not current:
            current = self.m("SELECT last FROM prices WHERE symbol=? ORDER BY ts DESC LIMIT 1", (sym,))
        for trade in out["paper_trades"]:
            trade["last"] = current[0]["last"] if current else (trade["exit_price"] or trade["entry"])
        return out

    def _rq(self):
        rp = Path(self.cfg.state_dir) / "research.db"
        return (lambda sql, args=(): self._q(str(rp), sql, args)) if rp.exists() else None

    def _names(self) -> dict:
        """symbol → 종목명 (종목 정보 → 지난 유니버스 → 최신 유니버스 순으로 덮어써서, 유니버스에서 빠진 종목도 이름이 나오게).
        5분 캐시 (11/09: 보유·체결·신호·이벤트 화면이 3초마다 4만 줄을 새로 읽어 대시보드가 밀림)."""
        c = getattr(self, "_names_c", None)
        if c and time.monotonic() - c[0] < 300:
            return c[1]
        names = {r["symbol"]: r["name"] for r in self.m("SELECT symbol, name FROM stock_info WHERE name IS NOT NULL AND name != ''")}
        names.update({r["symbol"]: r["name"] for r in self.m(
            "SELECT symbol, name FROM universe WHERE name IS NOT NULL ORDER BY snapshot_date")})
        self._names_c = (time.monotonic(), names)
        return names

    def detections(self, hours: int = 36) -> dict:
        """조기 감지 표: 알림마다 감지가 → 지금·최고, 결과, 과거 같은 알림의 실제 적중률, 위 매물."""
        from .. import alertperf, overhead
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        out = alertperf.rows(self.m, self._rq(), since, limit=200)
        names = self._names()
        for r in out:
            tg = self.m("SELECT tags FROM stock_tags WHERE symbol=? ORDER BY d0 DESC LIMIT 1", (r["symbol"],))
            r["name"] = names.get(r["symbol"])
            r["tags"] = json.loads(tg[0]["tags"] or "[]") if tg else []
            oh = overhead.for_symbol(self.m, r["symbol"], r.get("price"), before=r.get("date"))   # 알림 그때 기준
            r["overhead"] = overhead.label(oh)
        return {"rows": out, "stats": self.detection_stats()}

    def briefing(self) -> dict:
        """홈 '오늘 브리핑': 뒤에서 1분에 한 번만 계산하고 요청은 기다리지 않음.
        (11/09: 계산 10초+ 인데 화면이 3초마다 요청 → 캐시가 차기 전에 계산이 계속 겹쳐 스레드 90개·대시보드 전체 수십 초)
        첫 계산이 끝나기 전엔 수집기가 03:45 ET 에 남긴 state/briefing.json."""
        from .. import briefing, rankmodel
        b = rankmodel.background("briefing", (self.market_db,), lambda: briefing.build(self.m, self.market_db, self._rq()), 60)
        if b:
            return b
        try:
            return json.loads((Path(self.cfg.state_dir) / "briefing.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _shared("briefing-first", 60, lambda: briefing.build(self.m, self.market_db, self._rq()))

    def account(self) -> dict:
        """수집기가 10초마다 남기는 토스 실제 계좌 (state/account.json)."""
        try:
            return json.loads((Path(self.cfg.state_dir) / "account.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def detection_stats(self) -> dict:
        """10분 캐시 (끝난 거래일 전부를 다시 보므로)."""
        import time
        from .. import alertperf
        c = getattr(self, "_dstats", None)
        if c and time.time() - c[0] < 600:
            return c[1]
        st = alertperf.stats(self.m, self._rq())
        self._dstats = (time.time(), st)
        return st

    def profile(self, sym: str) -> dict:
        """회사 개요·실적 발표일 (Nasdaq 공개 데이터, 12시간 캐시)."""
        import re
        import time
        import requests
        sym = sym.upper()
        if not re.fullmatch(r"[A-Z.]{1,8}", sym or ""):
            return {}
        cache = Path(self.cfg.state_dir) / "profile_cache" / f"{sym}.json"
        try:
            if time.time() - cache.stat().st_mtime < 12 * 3600:
                return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
        get = lambda u: (requests.get(u, headers=h, timeout=10).json() or {}).get("data") or {}
        out: dict = {"symbol": sym}
        try:
            sd = (get(f"https://api.nasdaq.com/api/quote/{sym}/summary?assetclass=stocks").get("summaryData") or {})
            v = lambda k: (sd.get(k) or {}).get("value")
            out.update(exchange=v("Exchange"), sector=v("Sector"), industry=v("Industry"), market_cap=v("MarketCap"),
                       avg_volume=v("AverageVolume"), range52=v("FiftTwoWeekHighLow"), prev_close=v("PreviousClose"))
            cp = get(f"https://api.nasdaq.com/api/company/{sym}/company-profile")
            out.update(region=(cp.get("Region") or {}).get("value"), description=(cp.get("CompanyDescription") or {}).get("value"),
                       company=(cp.get("CompanyName") or {}).get("value"))
            ed = get(f"https://api.nasdaq.com/api/analyst/{sym}/earnings-date")
            txt = " ".join(x for x in [ed.get("announcement"), (ed.get("eQRResposeModel") or {}).get("boldText")] if x)
            m = re.search(r"([A-Z][a-z]{2} \d{1,2}, \d{4})", txt + " " + (ed.get("reportText") or ""))
            out["earnings"] = m.group(1) if m else None
        except Exception as e:
            out["error"] = str(e)[:120]
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        return out

    def status(self) -> dict:
        """수집기가 15초마다 남기는 상태 (웹소켓·구독·마지막 체결)."""
        try:
            return json.loads((Path(self.cfg.state_dir) / "collector_status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def watch_symbols(self) -> set[str] | None:
        """현재 수집기가 고른 감시 종목. 구버전 상태 파일은 최근 호가 90초 묶음으로 복원한다."""
        st = self.status()
        if st.get("watch_symbols"):
            return {str(s).upper() for s in st["watch_symbols"]}
        latest = self.m("SELECT MAX(ts) AS ts FROM quotes")
        ts = latest[0]["ts"] if latest else None
        if not ts:
            return None
        rows = self.m("SELECT DISTINCT symbol FROM quotes WHERE ts=?", (ts,))
        return {r["symbol"] for r in rows} or None

    def dilution(self):
        """SEC_USER_AGENT 가 있으면 공시 판정 (희석 점수·부양 동기). 처음 한 번만 만든다."""
        if not hasattr(self, "_dil"):
            self._dil = None
            if self.cfg.sec_user_agent and not self.cfg.state_dir.startswith("state_demo"):
                from ..dilution import DilutionService
                from ..screener.edgar import EdgarClient
                self._dil = DilutionService(EdgarClient(self.cfg.sec_user_agent), f"{self.cfg.state_dir}/edgar_cache")
        return self._dil

    def bigruns(self) -> dict | None:
        """python -m pennybot bigruns 의 최신 결과 (대박 급등 사례·비교군)."""
        runs = sorted(Path(self.cfg.state_dir, "research").glob("bigruns-*.json"), reverse=True)
        try:
            return json.loads(runs[0].read_text(encoding="utf-8")) if runs else None
        except ValueError:
            return None

    def chart30(self) -> dict | None:
        """python -m pennybot chart30 의 최신 결과 (급등 전 30일 차트 조건)."""
        runs = sorted(Path(self.cfg.state_dir, "research").glob("chart30-*.json"), reverse=True)
        try:
            return json.loads(runs[0].read_text(encoding="utf-8")) if runs else None
        except ValueError:
            return None

    def research_hist(self) -> dict | None:
        """python -m pennybot research 의 최신 결과."""
        runs = sorted(Path(self.cfg.state_dir, "research").glob("*/report.json"), reverse=True)
        if not runs:
            return None
        try:
            return json.loads(runs[0].read_text(encoding="utf-8"))
        except ValueError:
            return None

    def shorts(self) -> list[dict]:
        """감시 종목(최근 호가를 받는 종목) + 보유 종목의 공매도·대차, 대차 수수료 높은 순."""
        from ..brief import watch_shorts
        last = self.m("SELECT MAX(ts) AS ts FROM quotes")
        syms = []
        if last and last[0]["ts"]:
            since = (datetime.fromisoformat(last[0]["ts"]) - timedelta(minutes=15)).isoformat(timespec="seconds")
            syms = [r["symbol"] for r in self.m("SELECT DISTINCT symbol FROM quotes WHERE ts >= ?", (since,))]
        held = [r["symbol"] for r in self.t("SELECT DISTINCT symbol FROM trades WHERE status IN ('PENDING','OPEN','EXITING')")]
        rows = watch_shorts(self.market_db, list(dict.fromkeys(held + syms))[:150])
        for r in rows:
            r["held"] = r["symbol"] in held
        return sorted(rows, key=lambda r: (not r["held"], -(r["fee_rate"] or 0), -(r["short_ratio"] or 0)))

    def events(self, limit: int = 40) -> list[dict]:
        """'방금 일어난 일' (수집기 이벤트, 최신순)."""
        rows = self.m("SELECT ts, symbol, kind, text, value FROM events ORDER BY ts DESC LIMIT ?", (limit,))
        names = self._names()
        for r in rows:
            r["name"] = names.get(r["symbol"])
        return rows

    def daily(self, sym: str, n: int = 90) -> list[list]:
        """차트용 일봉 [d, o, h, l, c, v] (수집기 daily_bars, 없으면 과거 검증 DB)."""
        sym = sym.upper()
        rows = self.m("SELECT d, open, high, low, close, volume FROM daily_bars WHERE symbol=? ORDER BY d DESC LIMIT ?", (sym, n))
        if not rows:
            rows = self._q(str(Path(self.cfg.state_dir) / "research.db"),
                           "SELECT d, open, high, low, close, volume FROM daily_bars WHERE symbol=? ORDER BY d DESC LIMIT ?", (sym, n))
        return [[r["d"], r["open"], r["high"], r["low"], r["close"], r["volume"]] for r in reversed(rows)]

    def accum(self, sym: str) -> dict:
        sym = sym.upper()
        from ..accum import compute
        res = compute([(b[0], b[1], b[2], b[3], b[4], b[5]) for b in self.daily(sym, 260)])
        try:
            sh = self.m("SELECT short_volume, total_volume FROM short_volume WHERE symbol=? ORDER BY trade_date DESC LIMIT 6", (sym,))
        except Exception:
            sh = []
        ratios = [r["short_volume"] / r["total_volume"] for r in sh if r["total_volume"]]
        res["short_ratio"] = ratios[0] if ratios else None
        res["short_5d"] = sum(ratios) / len(ratios) if ratios else None
        try:
            ins = self.m("SELECT COALESCE(SUM(insider_buy_usd),0) AS s FROM filings WHERE symbol=? AND form='4' AND accepted>=?",
                         (sym, (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()))
        except Exception:
            ins = []
        res["insider_180d"] = ins[0]["s"] if ins else 0
        return res

    def equity(self, days: int) -> list[dict]:
        if not days or days <= 0:
            return self.t("SELECT ts, equity, cash, day_pnl FROM equity WHERE ts>=? ORDER BY ts", (self.view_since,)) if self.view_since else self.t("SELECT ts, equity, cash, day_pnl FROM equity ORDER BY ts")
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        if self.view_since:
            since = max(since, self.view_since)
        return self.t("SELECT ts, equity, cash, day_pnl FROM equity WHERE ts >= ? ORDER BY ts", (since,))

    def strategies(self) -> list[dict]:
        controls = self.control.load()
        ctl = controls["strategies"]
        limit_overrides = (controls.get("limits") or {}).get("strategy_max_positions") or {}
        rows = self.t("""SELECT strategy, COUNT(*) AS trades, SUM(pnl > 0) AS wins, SUM(pnl) AS pnl,
                         AVG(pnl) AS expectancy, AVG(pnl_pct) AS avg_pct
                         FROM trades WHERE status='CLOSED' AND exit_ts>=? GROUP BY strategy""", (self.view_since,)) if self.view_since else self.t("""SELECT strategy, COUNT(*) AS trades, SUM(pnl > 0) AS wins, SUM(pnl) AS pnl,
                         AVG(pnl) AS expectancy, AVG(pnl_pct) AS avg_pct
                         FROM trades WHERE status='CLOSED' GROUP BY strategy""")
        by = {r["strategy"]: r for r in rows}
        kst_midnight = datetime.now(timezone(timedelta(hours=9))).replace(hour=0, minute=0, second=0, microsecond=0)
        today_start = kst_midnight.astimezone(timezone.utc).isoformat(timespec="seconds")
        today_end = (kst_midnight + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
        if self.view_since:
            today_start = max(today_start, self.view_since)
        today_rows = {r["strategy"]: r for r in self.t(
            "SELECT strategy, COUNT(*) AS trades, SUM(pnl) AS pnl FROM trades "
            "WHERE status='CLOSED' AND exit_ts>=? AND exit_ts<? GROUP BY strategy",
            (today_start, today_end))} if today_start < today_end else {}
        n = self.cfg.trading.auto_disable_trades
        out = []
        for name, params in self.cfg.trading.strategies.items():
            if not params.get("enabled", True):   # config.yaml 에서 켠 전략만 대시보드에 노출
                continue
            r = by.get(name, {})
            recent = self.t("SELECT pnl FROM trades WHERE status='CLOSED' AND strategy=? "
                            + ("AND exit_ts>=? " if self.view_since else "") + "ORDER BY id DESC LIMIT ?",
                            (name, self.view_since, n) if self.view_since else (name, n))
            auto_off = n > 0 and len(recent) >= n and sum(x["pnl"] for x in recent) / n < 0
            from ..trading.rules7 import COMMON_RULE, RULES
            from ..trading.strategies import GROUP_OF, GROUP_ORDER
            out.append({"strategy": name, "strategy_name": self._strat_names().get(name, name),
                        "group": GROUP_OF.get(name, "기타"), "rule": RULES.get(name), "common_rule": COMMON_RULE if name in RULES else None, "group_order": GROUP_ORDER.index(GROUP_OF[name]) if name in GROUP_OF else 99,
                        "config_enabled": params.get("enabled", True),
                        "max_positions": limit_overrides.get(name, params.get("max_positions", 0)),
                        "toggle": ctl.get(name, True), "auto_disabled": auto_off,
                        "trades": r.get("trades", 0), "win_rate": (r["wins"] / r["trades"]) if r.get("trades") else None,
                        "pnl": r.get("pnl") or 0.0, "expectancy": r.get("expectancy"), "avg_pct": r.get("avg_pct"),
                        "today_trades": (today_rows.get(name) or {}).get("trades", 0),
                        "today_pnl": (today_rows.get(name) or {}).get("pnl", 0.0) or 0.0,
                        "open": self.t("SELECT COUNT(*) AS n FROM trades WHERE strategy=? AND status IN "
                                       "('PENDING','OPEN','EXITING')", (name,))[0]["n"]
                        if Path(self.trading_db).exists() else 0})
        return out

    def positions(self) -> list[dict]:
        rows = self.t("SELECT * FROM trades WHERE status IN ('PENDING','OPEN','EXITING') ORDER BY id")
        names, ko = self._names(), self._strat_names()
        for r in rows:
            r["name"] = names.get(r["symbol"])
            r["strategy_name"] = ko.get(r["strategy"], r["strategy"])
        for r in rows:
            p = self.m("SELECT last, ts FROM prices WHERE symbol=? ORDER BY ts DESC LIMIT 1", (r["symbol"],))
            r["last"] = p[0]["last"] if p else None
            r["last_ts"] = p[0]["ts"] if p else None
            if r["last"] and r["entry_price"] and r["remaining"]:
                r["unrealized"] = (r["last"] - r["entry_price"]) * r["remaining"]
                r["unrealized_pct"] = (r["last"] / r["entry_price"] - 1) * 100
        return rows

    def orders(self, limit: int) -> list[dict]:
        if self.view_since:
            active = [name for name, p in self.cfg.trading.strategies.items() if p.get("enabled")]
            if not active:
                return []
            slots = ",".join("?" for _ in active)
            rows = self.t("SELECT o.* FROM orders o JOIN trades t ON t.id=o.trade_id "
                          f"WHERE o.ts>=? AND t.strategy IN ({slots}) "
                          "ORDER BY COALESCE(o.updated, o.ts) DESC, o.ts DESC, o.order_id DESC LIMIT ?",
                          (self.view_since, *active, limit))
        else:
            rows = self.t("SELECT * FROM orders ORDER BY COALESCE(updated, ts) DESC, ts DESC, order_id DESC LIMIT ?", (limit,))
        names, ko = self._names(), self._strat_names()
        strat = {r["id"]: r["strategy"] for r in self.t("SELECT id, strategy FROM trades")}
        for r in rows:
            r["name"] = names.get(r["symbol"])
            r["strategy_name"] = ko.get(strat.get(r["trade_id"]), strat.get(r["trade_id"]))
        return rows

    def trades(self, limit: int) -> list[dict]:
        if self.view_since:
            active = [name for name, p in self.cfg.trading.strategies.items() if p.get("enabled")]
            if not active:
                return []
            slots = ",".join("?" for _ in active)
            rows = self.t(f"SELECT * FROM trades WHERE status='CLOSED' AND exit_ts>=? AND strategy IN ({slots}) "
                          "ORDER BY exit_ts DESC, id DESC LIMIT ?", (self.view_since, *active, limit))
        else:
            rows = self.t("SELECT * FROM trades WHERE status='CLOSED' ORDER BY exit_ts DESC, id DESC LIMIT ?", (limit,))
        names, ko = self._names(), self._strat_names()
        for r in rows:
            r["name"] = names.get(r["symbol"])
            r["strategy_name"] = ko.get(r["strategy"], r["strategy"])
        return rows

    def virtual_signals(self, limit: int) -> list[dict]:
        paper_sources = [source for source, strategy in (("A1", "alert_limit"), ("M1", "model_pick"), ("D1", "deep_limit"), ("B1", "breakout_mimic"))
                         if self.cfg.mode == "paper" and self.cfg.trading.strategies.get(strategy, {}).get("enabled")]
        excluded = (" AND (v.strat IS NULL OR v.strat NOT IN (" + ",".join("?" for _ in paper_sources) + "))") if paper_sources else ""
        return self.m("SELECT v.*, (SELECT name FROM universe u WHERE u.symbol=v.symbol "
                      "ORDER BY snapshot_date DESC LIMIT 1) AS name "
                      "FROM vsignals v WHERE v.status != 'EXPIRED'" + excluded +
                      " ORDER BY (v.status='OPEN') DESC, v.opened DESC LIMIT ?", (*paper_sources, limit))

    def _strat_names(self) -> dict:
        from ..trading.strategies import STRATEGY_KO
        return STRATEGY_KO

    def signals(self, limit: int) -> list[dict]:
        rows = self.t("SELECT * FROM signals ORDER BY ts DESC, ok DESC, score DESC LIMIT ?", (limit,))
        names = self._names()
        for r in rows:
            r["name"] = names.get(r["symbol"])
        return rows

    def signal_reasons(self, hours: int) -> dict:
        """'왜 매매를 안 하는지' 바로 보려고 — 최근 N시간 탈락 사유를 뭉뚱그려 세어본다.
        사유 문구는 전략마다 조금씩 다르지만(스프레드 %, 가격범위, 세션 등) 앞부분 패턴으로 묶는다."""
        import re
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
        latest = self.t("""
            SELECT reason, strategy, ok FROM (
              SELECT reason, strategy, symbol, ok,
                     ROW_NUMBER() OVER (PARTITION BY symbol, strategy ORDER BY ts DESC, rowid DESC) AS rn
              FROM signals WHERE ts>=?
            ) WHERE rn=1
        """, (since,))
        rows = [r for r in latest if not r["ok"]]
        buckets = [
            (re.compile(r"매수 시간 아님"), "매수 시간 아님 (세션 제한)"),
            (re.compile(r"스프레드"), "스프레드 너무 넓음"),
            (re.compile(r"가격범위 밖"), "가격범위 밖 ($0.5~$5)"),
            (re.compile(r"희석|상폐"), "희석/상폐 공시 차단"),
            (re.compile(r"펌프 위험"), "펌프 위험 신호"),
            (re.compile(r"공매도"), "공매도 비율·급증"),
            (re.compile(r"이미.*늦음"), "이미 많이 움직여서 늦음"),
            (re.compile(r"고점 대비 밀림"), "고점 대비 밀림"),
            (re.compile(r"저점 갱신 중"), "아직 저점 갱신 중"),
            (re.compile(r"^리스크:"), "리스크 관리에 막힘"),
            (re.compile(r"호가 없음"), "호가 없음"),
        ]
        counts: dict[str, int] = {}
        total = len(rows)
        for r in rows:
            label = next((lab for pat, lab in buckets if pat.search(r["reason"] or "")), "기타")
            counts[label] = counts.get(label, 0) + 1
        top = sorted(counts.items(), key=lambda x: -x[1])
        return {"hours": hours, "total_rejected": total,
               "total_scans": len(latest),
               "top": [{"reason": lab, "count": c} for lab, c in top]}

    # ---------- 수집 상태 ----------
    def collector(self) -> dict:
        r = self.m("SELECT MAX(trade_date) AS d FROM prices")
        d = r[0]["d"] if r else None
        per = {s: {"session": s, "prices": 0, "quotes": 0, "quotes_empty": 0, "bars": 0, "symbols_quoted": 0}
               for s in SESSIONS}
        if d:
            for x in self.m("SELECT session, COUNT(*) AS n FROM prices WHERE trade_date=? GROUP BY session", (d,)):
                per.get(x["session"], {})["prices"] = x["n"]
            for x in self.m("""SELECT session, COUNT(*) AS n, SUM(bid IS NULL OR ask IS NULL) AS empty,
                               COUNT(DISTINCT CASE WHEN bid IS NOT NULL AND ask IS NOT NULL THEN symbol END) AS syms
                               FROM quotes WHERE trade_date=? GROUP BY session""", (d,)):
                if x["session"] in per:
                    per[x["session"]].update(quotes=x["n"], quotes_empty=x["empty"] or 0, symbols_quoted=x["syms"])
            for x in self.m("SELECT session, COUNT(*) AS n FROM bars_1m WHERE trade_date=? GROUP BY session", (d,)):
                per.get(x["session"], {})["bars"] = x["n"]
        last = {}
        for table in ("prices", "quotes", "bars_1m", "rankings"):
            q = self.m(f"SELECT MAX(ts) AS ts FROM {table}")
            last[table] = q[0]["ts"] if q else None
        f = self.m("SELECT MAX(accepted) AS ts, COUNT(*) AS n FROM filings")
        u = self.m("SELECT snapshot_date, COUNT(*) AS n FROM universe GROUP BY snapshot_date "
                   "ORDER BY snapshot_date DESC LIMIT 1")
        spreads = {x["session"]: x["med"] for x in self.m(
            "SELECT session, AVG(spread_med_pct) AS med FROM session_summary WHERE trade_date=? GROUP BY session",
            (d,))} if d else {}
        for s in per:
            per[s]["spread_med_pct"] = spreads.get(s)
        return {"trade_date": d, "sessions": list(per.values()), "last": last,
                "filings": f[0] if f else None, "universe": u[0] if u else None}

    # ---------- 급등주 추적 ----------
    def runners(self, days: int = 10) -> dict:
        """급등주 기록 + 다음 영업일 결과(급등일 종가 대비 데이마켓 마지막·프리마켓 마지막·정규장 첫 가격)."""
        dates = [r["trade_date"] for r in self.m(
            "SELECT DISTINCT trade_date FROM runners ORDER BY trade_date DESC LIMIT ?", (days,))]
        rows = []
        for d in dates:
            nxt = self.m("SELECT MIN(trade_date) AS d FROM prices WHERE trade_date > ?", (d,))
            nd = nxt[0]["d"] if nxt else None
            for r in self.m("SELECT * FROM runners WHERE trade_date=? ORDER BY change_pct DESC", (d,)):
                out = {}
                if nd:
                    for key, sess, order in (("day", "DAY", "DESC"), ("pre", "PRE", "DESC"), ("open", "REGULAR", "ASC")):
                        q = self.m(f"SELECT last FROM prices WHERE symbol=? AND trade_date=? AND session=? "
                                   f"ORDER BY ts {order} LIMIT 1", (r["symbol"], nd, sess))
                        out[key] = (q[0]["last"] / r["close"] - 1) if q and r["close"] else None
                rows.append({**r, "next_date": nd, "ret": out})
        buckets: dict[str, list] = {}
        for r in rows:
            v = r["ret"].get("open")
            if v is not None:
                buckets.setdefault(r.get("dilution_bucket") or "unknown", []).append(v)
        summary = []
        for b in ("low", "mid", "high", "unknown"):
            xs = sorted(buckets.get(b, []))
            summary.append({"bucket": b, "n": len(xs), "mean": sum(xs) / len(xs) if xs else None,
                            "median": xs[len(xs) // 2] if xs else None,
                            "hit": sum(1 for x in xs if x > 0) / len(xs) if xs else None})
        return {"rows": rows, "by_bucket": summary}

    def dilution_events(self, limit: int) -> list[dict]:
        rows = self.m("""SELECT symbol, form, items, events, direction, amount, accepted, session, trade_date,
                         insider_buy_usd, NULL AS title, detail FROM filings
                         WHERE (events IS NOT NULL AND events != '') OR insider_buy_usd > 0
                            OR (detail IS NOT NULL AND detail NOT IN ('', '{}'))
                         ORDER BY accepted DESC LIMIT ?""", (limit,))
        from ..filing_detail import summary
        for r in rows:
            d = json.loads(r.pop("detail") or "{}")
            px = self.m("SELECT last FROM prices WHERE symbol=? AND ts <= ? ORDER BY ts DESC LIMIT 1", (r["symbol"], r["accepted"]))
            r["summary"] = summary(r["form"], d, px[0]["last"] if px else None)
            r["items_ko"] = d.get("items")
            r["headline"] = d.get("headline")
        rows += self.m("""SELECT symbol, 'NEWS' AS form, '' AS items, events, direction, NULL AS amount,
                          published AS accepted, session, trade_date, NULL AS insider_buy_usd, title FROM news
                          WHERE events IS NOT NULL AND events != '' ORDER BY published DESC LIMIT ?""", (limit,))
        rows = sorted(rows, key=lambda r: r["accepted"] or "", reverse=True)[:limit]
        names = self._names()
        for r in rows:
            r["name"] = names.get(r["symbol"])
        return rows

    # ---------- 핵심 가설 점검 ----------
    def research(self, days: int = 20) -> list[dict]:
        """영업일별: 직전 영업일 주목 종목(랭킹)의 '데이마켓 종가 → 정규장 시가' 수익률 vs 나머지 종목."""
        dates = [r["trade_date"] for r in self.m(
            "SELECT DISTINCT trade_date FROM session_summary ORDER BY trade_date DESC LIMIT ?", (days,))]
        out = []
        for i, d in enumerate(dates):
            prev = dates[i + 1] if i + 1 < len(dates) else None
            rows = self.m("""SELECT a.symbol, a.close AS day_close, b.open AS reg_open
                             FROM session_summary a JOIN session_summary b
                               ON a.symbol=b.symbol AND a.trade_date=b.trade_date
                             WHERE a.trade_date=? AND a.session='DAY' AND b.session='REGULAR'
                               AND a.close > 0 AND b.open > 0""", (d,))
            attn = {r["symbol"] for r in self.m(
                """SELECT DISTINCT symbol FROM rankings WHERE trade_date=? AND session IN ('REGULAR','AFTER')""",
                (prev,))} if prev else set()
            groups = {"attention": [], "others": []}
            for r in rows:
                groups["attention" if r["symbol"] in attn else "others"].append(r["reg_open"] / r["day_close"] - 1)
            item = {"trade_date": d}
            for g, xs in groups.items():
                xs.sort()
                item[g] = {"n": len(xs), "mean": sum(xs) / len(xs) if xs else None,
                           "median": xs[len(xs) // 2] if xs else None,
                           "hit": sum(1 for x in xs if x > 0) / len(xs) if xs else None}
            out.append(item)
        return list(reversed(out))


def _backtests(state_dir: str, limit: int = 10) -> list[dict]:
    """python -m pennybot backtest 결과 (state/backtests/*/report.json), 최신순."""
    out = []
    for f in sorted(Path(state_dir, "backtests").glob("*/report.json"), reverse=True)[:limit]:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        r["run"] = f.parent.name
        if out:
            r.pop("trades", None)      # 최신 실행만 개별 매매까지
        out.append(r)
    return out


def _reports(state_dir: str, limit: int = 30) -> list[dict]:
    """일일 리포트 (state/reports/<영업일>.txt + .json), 최신순."""
    out = []
    for f in sorted(Path(state_dir, "reports").glob("*.txt"), reverse=True)[:limit]:
        row = {"trade_date": f.stem, "text": f.read_text(encoding="utf-8")}
        try:
            j = json.loads(f.with_suffix(".json").read_text(encoding="utf-8"))
            row.update(net=j["day"]["net"], trades=j["day"]["trades"], wins=j["day"]["wins"])
        except (OSError, ValueError, KeyError):
            pass
        out.append(row)
    return out


class Handler(BaseHTTPRequestHandler):
    data: Data = None  # 서버 생성 시 주입
    timeout = 60       # 끊긴 연결(CLOSE_WAIT)을 붙잡고 스레드가 남지 않게

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        """PENNYBOT_DASHBOARD_PASSWORD 가 있으면 HTTP Basic 비밀번호를 확인한다 (아이디는 아무거나)."""
        pw = self.data.cfg.dashboard_password
        if not pw:
            return True
        h = self.headers.get("Authorization") or ""
        try:
            given = base64.b64decode(h[6:]).decode("utf-8").partition(":")[2] if h.startswith("Basic ") else ""
        except ValueError:
            given = ""
        if hmac.compare_digest(given.encode(), pw.encode()):
            return True
        body = b'{"error": "password required"}'
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="pennybot", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def _readonly(self) -> bool:
        """비밀번호 없이 외부 주소(터널)로 들어온 요청은 보기만: 주소를 아는 누구나 청산·정지를 누를 수 있게 되므로."""
        host = urlparse("//" + (self.headers.get("Host") or "")).hostname
        return not self.data.cfg.dashboard_password and host not in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._authorized():
            return
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/live":
            return self._live_stream()
        n = lambda k, d: max(1, min(int(qs.get(k, d)), 1000))
        d = self.data
        routes = {
            "/api/overview": lambda: {**d.overview(), "readonly": self._readonly()},
            "/api/equity": lambda: d.equity(n("days", 7)),
            "/api/accum": lambda: d.accum(qs.get("s", "")[:12]),
            "/api/strategies": lambda: d.strategies(),
            "/api/positions": lambda: d.positions(),
            "/api/orders": lambda: d.orders(n("limit", 50)),
            "/api/trades": lambda: d.trades(n("limit", 50)),
            "/api/signals": lambda: d.signals(n("limit", 200)),
            "/api/signal_reasons": lambda: d.signal_reasons(n("hours", 6)),
            "/api/collector": lambda: d.collector(),
            "/api/research": lambda: d.research(n("days", 20)),
            "/api/runners": lambda: d.runners(n("days", 10)),
            "/api/dilution": lambda: d.dilution_events(n("limit", 60)),
            "/api/backtests": lambda: _backtests(d.cfg.state_dir, n("limit", 10)),
            "/api/reports": lambda: _reports(d.cfg.state_dir, n("limit", 30)),
            "/api/shorts": lambda: d.shorts(),
            "/api/events": lambda: d.events(n("limit", 40)),
            "/api/vsignals": lambda: d.virtual_signals(n("limit", 100)),
            "/api/daily": lambda: d.daily(qs.get("s", "")[:12], n("n", 90)),
            "/api/precursor": lambda: __import__("pennybot.precursor", fromlist=["ranked"]).ranked(
                d.market_db, n("limit", 300), only_active=False, symbols=d.watch_symbols()),
            "/api/condscan": lambda: __import__("pennybot.condscan", fromlist=["scan"]).scan(
                d.market_db, qs.get("n", "추세 돌파")[:40], d.cfg.state_dir),
            "/api/dna": lambda: __import__("pennybot.dna", fromlist=["latest"]).latest(d.market_db),
            "/api/symbol": lambda: d.symbol(qs.get("s", "")[:12]),
            "/api/symbol_extra": lambda: d.symbol_extra(qs.get("s", "")[:12]),
            "/api/profile": lambda: d.profile(qs.get("s", "")[:12]),
            "/api/settings": lambda: __import__("pennybot.settings", fromlist=["load"]).load(d.cfg.state_dir),
            "/api/status": lambda: d.status(),
            "/api/detections": lambda: d.detections(n("hours", 36)),
            "/api/briefing": lambda: d.briefing(),
            "/api/account": lambda: d.account(),
            "/api/research_hist": lambda: d.research_hist(),
            "/api/bigruns": lambda: d.bigruns(),
            "/api/chart30": lambda: d.chart30(),
        }
        if u.path in routes:
            try:
                if u.path in SHARED_TTL:                 # 무거운 화면: 같은 요청이 몰리면 한 번만 계산해 같이 쓴다
                    return self._json(_shared(u.path + "?" + (u.query or ""), SHARED_TTL[u.path], routes[u.path]))
                return self._json(routes[u.path]())
            except Exception as e:
                log.exception("API 오류 %s", u.path)
                return self._json({"error": str(e)}, 500)
        if u.path in ("/", "/index.html"):
            body = (STATIC / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")   # 항상 새 파일 (수정 직후 브라우저 캐시 방지)
            self.end_headers()
            return self.wfile.write(body)
        self._json({"error": "not found"}, 404)

    LIVE_EVERY = 1.0
    LIVE_MAX_SEC = 600            # 한 연결 최대 10분 (브라우저가 알아서 다시 붙음 — 끊긴 연결이 스레드를 붙잡지 않게)

    def _live_stream(self):
        """가격과 최근 60초·180초 체결 수량·대금을 1초마다 전송한다."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        db = self.data.market_db
        last: dict = {}
        since = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
        t_end = time.monotonic() + self.LIVE_MAX_SEC
        try:
            while time.monotonic() < t_end:
                t0 = time.monotonic()
                out: dict = {}
                try:
                    con = sqlite3.connect(ro_uri(db), uri=True)
                    try:
                        try:
                            for s_, ts_, px_ in con.execute(
                                "SELECT symbol, ts, last FROM price_now WHERE ts >= ? AND last > 0", (since,)):
                                out[s_] = (px_, ts_, None, None, None, None, None)
                        except sqlite3.OperationalError:
                            pass
                        try:
                            flow_cut = (datetime.now(timezone.utc) - timedelta(seconds=180)).isoformat()
                            for s_, ts_, px_, vol_, amt_, vol3_, amt3_ in con.execute(
                                "SELECT symbol, ts, last, vol_60s, amt_60s, vol_180s, amt_180s FROM live_tick "
                                "WHERE ts >= ? AND last > 0", (flow_cut,)):
                                prior = out.get(s_)
                                price, price_ts = (prior[0], prior[1]) if prior and prior[1] > ts_ else (px_, ts_)
                                out[s_] = (price, price_ts, vol_, amt_, ts_, vol3_, amt3_)
                        except sqlite3.OperationalError:
                            pass
                    finally:
                        con.close()
                except sqlite3.Error:
                    pass
                since = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
                sent = {k: v for k, v in out.items() if last.get(k) != v}
                last.update(out)
                out = sent
                if out:
                    msg = json.dumps(out, separators=(",", ":"))
                    self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(max(0.05, self.LIVE_EVERY - (time.monotonic() - t0)))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_POST(self):
        if not self._authorized():
            return
        if urlparse(self.path).path not in ("/api/control", "/api/settings", "/api/mode"):
            return self._json({"error": "not found"}, 404)
        origin = self.headers.get("Origin") or ""
        host = self.headers.get("Host") or ""
        if not origin or urlparse(origin).netloc != host:
            return self._json({"error": "같은 출처의 요청만 허용합니다."}, 403)
        if self._readonly():
            return self._json({"error": "외부 주소에서는 보기만 됩니다. 조작은 이 컴퓨터나 텔레그램으로"
                                        " (.env 에 PENNYBOT_DASHBOARD_PASSWORD 를 넣으면 외부에서도 조작 가능)."}, 403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._json({"error": "잘못된 JSON"}, 400)
        if urlparse(self.path).path == "/api/mode":
            mode = body.get("mode")
            if mode not in ("paper", "live"):
                return self._json({"error": "mode 는 paper 또는 live"}, 400)
            if mode == "live":
                if not _live_order_supported():
                    return self._json({"error": "LS 연결은 시세 전용입니다. 현재 매매 엔진은 LS 실거래 주문을 지원하지 않습니다."}, 400)
                if os.environ.get("PENNYBOT_LIVE_CONFIRM") != "YES":
                    return self._json({"error": ".env 에 PENNYBOT_LIVE_CONFIRM=YES 가 필요합니다."}, 403)
                n = self.data.t("SELECT COUNT(*) AS n FROM trades WHERE status IN ('PENDING','OPEN','EXITING')")[0]["n"]
                if n:
                    return self._json({"error": f"보유/진행 중 {n}건 — 모두 정리된 뒤에 전환할 수 있습니다."}, 400)
            cfg = Path("config.yaml")
            txt = cfg.read_text(encoding="utf-8")
            txt = re.sub(r"(?m)^mode:.*$", f"mode: {mode}", txt, count=1)
            cfg.write_text(txt, encoding="utf-8")
            Path(self.data.cfg.state_dir, "restart.flag").write_text(mode, encoding="utf-8")
            log.warning("모드 전환 요청: %s", mode)
            return self._json({"mode": mode, "restart": True})
        if urlparse(self.path).path == "/api/settings":
            from .. import settings
            d = settings.save(self.data.cfg.state_dir, body)
            log.info("설정 변경: %s", body)
            return self._json(d)
        ctl = self.data.control
        if "kill" in body:
            d = ctl.update(kill=bool(body["kill"]))
        elif body.get("flatten") is True:
            d = ctl.update(flatten=True)
        elif "limits" in body:
            import math
            limits = body["limits"]
            if not isinstance(limits, dict) or not limits:
                return self._json({"error": "한도 설정 형식이 잘못됐습니다."}, 400)
            bounds = {"max_open_positions": (0, 100), "cash_per_trade_pct": (1, 100),
                      "max_position_pct": (1, 100), "max_position_usd": (1, 1_000_000),
                      "risk_per_trade_pct": (0.01, 10)}
            if any(k not in (*bounds, "strategy_max_positions") for k in limits):
                return self._json({"error": "알 수 없는 한도 항목입니다."}, 400)
            for key, value in limits.items():
                if key == "strategy_max_positions":
                    if not isinstance(value, dict) or any(
                        name not in self.data.cfg.trading.strategies or type(cap) is not int or not 0 <= cap <= 100
                        for name, cap in value.items()
                    ):
                        return self._json({"error": "전략별 보유 한도는 0~100의 정수입니다."}, 400)
                elif value is None:
                    if key != "cash_per_trade_pct":
                        return self._json({"error": f"{key} 값이 필요합니다."}, 400)
                else:
                    lo, hi = bounds[key]
                    if (isinstance(value, bool) or not isinstance(value, (int, float))
                            or not math.isfinite(value) or not lo <= value <= hi
                            or key == "max_open_positions" and type(value) is not int):
                        return self._json({"error": f"{key} 값이 허용 범위를 벗어났습니다."}, 400)
            d = ctl.update(limits=limits)
        elif "strategy" in body and body["strategy"] in self.data.cfg.trading.strategies:
            d = ctl.update(strategy=(body["strategy"], bool(body.get("enabled"))))
        elif "block_symbol" in body:
            d = ctl.update(block_symbol=str(body["block_symbol"])[:12])
        elif "unblock_symbol" in body:
            d = ctl.update(unblock_symbol=str(body["unblock_symbol"])[:12])
        else:
            return self._json({"error": "알 수 없는 제어 요청"}, 400)
        log.info("제어 변경: %s", body)
        self._json(d)


WARM_PATHS = ("/api/precursor?limit=300&all=1", "/api/detections?hours=36", "/api/vsignals?limit=500",
              "/api/events?limit=300", "/api/signal_reasons?hours=6", "/api/briefing", "/api/dna", "/api/collector")


def _warm_loop(cfg, host: str, port: int) -> None:
    """홈이 부르는 무거운 API 를 서버가 4초마다 미리 불러 캐시를 데워 둔다 — 사용자는 기다리지 않고, 10GB DB 파일 캐시도 식지 않는다."""
    import urllib.request
    hdr = {}
    if cfg.dashboard_password:
        hdr["Authorization"] = "Basic " + base64.b64encode(b"x:" + cfg.dashboard_password.encode()).decode()
    time.sleep(2)
    while True:
        for p in WARM_PATHS:
            try:
                urllib.request.urlopen(urllib.request.Request(f"http://{host}:{port}{p}", headers=hdr), timeout=60).read()
            except Exception:
                pass
        time.sleep(4)


def make_server(cfg, host: str = "127.0.0.1", port: int = 8050) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"data": Data(cfg)})
    srv = ThreadingHTTPServer((host, port), handler)
    threading.Thread(target=_warm_loop, args=(cfg, "127.0.0.1", port), name="warm", daemon=True).start()
    return srv


def serve(cfg, port: int = 8050, open_browser: bool = True) -> None:
    try:
        srv = make_server(cfg, port=port)
    except OSError as e:
        raise SystemExit(f"포트 {port} 를 열 수 없습니다 ({e}). 대시보드가 이미 켜져 있거나 다른 프로그램이 쓰는 중입니다."
                         f" 다른 포트로: dashboard --port 8060")
    url = f"http://127.0.0.1:{port}"
    print(f"대시보드: {url}  (이 창을 닫거나 Ctrl+C 로 종료)")
    if open_browser:
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
