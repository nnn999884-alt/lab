"""24시간 세션별 데이터 수집기.

하는 일 (주기는 config.collector):
  - 유니버스: 토스 /stocks/all(NASDAQ·NYSE·AMEX 보통주) → 현재가로 가격대 필터 → 하루 1번
  - 현재가: 유니버스 전체를 200개씩 묶어 매분 (데이마켓 포함 4 세션 모두)
  - 감시 종목(watch): 공시 뜬 종목 > 랭킹 종목 > 급변 종목 순으로 N개 선정
      → 호가 스냅샷 매분, 1분봉은 주기적으로 + 세션이 바뀔 때마다 동기화
  - 랭킹: 시장/토스 거래대금, 급등/급락 스냅샷
  - SEC 최신 공시(Form 4, 8-K, 424B*): 접수 시각 → 어느 세션에 공개됐는지 기록
  - 애프터마켓이 끝나면 그 영업일 세션 요약(session_summary) 생성
  - 휴장 중(주말 포함)엔 python -m pennybot research 를 틈틈이 자동으로 다시 돌려 과거 급등주 패턴(분석 탭)을 최신화 (research_refresh_days)

한 작업이 실패해도 나머지는 계속 돈다. 재시작해도 같은 키는 덮어쓰므로 안전하다.
"""
from __future__ import annotations

import json
from collections import deque
from pathlib import Path
import logging
import statistics
import time
from datetime import datetime, timedelta, timezone

from ..config import CollectorConfig
from ..dilution import classify
from ..screener import edgar as ed
from ..sessions import AFTER, CLOSED, DAY, ET, PRE, REGULAR, SessionCalendar
from ..toss_api import TossApiError
from .store import Store

log = logging.getLogger(__name__)

# '방금 일어난 일' 피드에 띄울 공시 판정 (형식적인 등록 효력·S-3 제출은 뺀다)
FEED_EVENTS = {"ATM_NEW", "ATM_TERMINATED", "PUBLIC_OFFERING", "REGISTERED_DIRECT", "PRIVATE_PLACEMENT",
               "SECURITIES_PURCHASE_AGREEMENT", "WARRANT_REPRICE", "WARRANT_INDUCEMENT", "CONVERTIBLE", "EQUITY_LINE",
               "OFFERING_TERMINATED", "REGISTRATION_WITHDRAWN", "BUYBACK", "COMPLIANCE_REGAINED", "FDA_APPROVAL",
               "MATERIAL_CONTRACT", "DELISTING_NOTICE", "REVERSE_SPLIT", "TAKEDOWN", "GOING_CONCERN", "LARGE_HOLDER"}

RANKINGS = [  # (type, duration)
    ("MARKET_TRADING_AMOUNT", "realtime"),
    ("TOSS_SECURITIES_TRADING_AMOUNT", "realtime"),
    ("MARKET_TRADING_VOLUME", "realtime"),
    ("TOSS_SECURITIES_TRADING_VOLUME", "realtime"),
    ("TOP_GAINERS", "1d"),
    ("TOP_LOSERS", "1d"),
    ("TURNOVER", "realtime"),      # 11/19: 회전율(거래량÷발행주식) 순위 — LS g3112 rankgubun 4 / 트레이딩뷰 거래대금÷시총
    ("LS_POPULAR", "realtime"),    # 11/19: LS 인기 TOP50(g3111) — 토스증권 순위(한국 개인 투자자가 많이 사는 종목)에 해당
]
# SCHEDULE 13D: 5% 이상 대량지분 취득 (2024-12 이후 EDGAR 양식 이름, 피드에서는 대상 회사가 'Subject' 행).
# 2026-11-05 검증(SEC 인덱스 2년치 423건): 다음날 시가 매수 3일 평균은 대조보다 +2~3%p 였지만 상위 1% 빼면 −1.4% —
# 매수 규칙이 아니라 '누가 지분을 샀다'는 참고 표시로만 쓴다.
EDGAR_FORMS = ["4", "8-K", "6-K", "424B4", "424B5", "424B3", "S-1", "F-1", "S-3", "F-3", "RW", "EFFECT", "SCHEDULE 13D"]
AFTER_MOVE_ALERT_PCT = 20.0   # '애프터마켓 누적 변동' 텔레그램은 정규장 종가 대비 이만큼 오른 것만 (나머지는 기록만)
EARLY20_MIN_TURN10 = 0.5   # '정규장 전 +20% 돌파' 알림: 직전 10분 회전율(%) 최소 (2026-11-05)
MAX_CANDLE_PAGES = 8  # 200봉 × 8 = 약 26시간 (하루 4 세션 전체)


def _tick_window(wins: dict, now_t: float, seconds: float) -> dict:
    """종목별 체결 창 → {종목: (최근 seconds 동안의 수량, 대금)}."""
    out = {}
    for k, w in list(wins.items()):
        v = a = 0.0
        for t, p, q in list(w):
            if now_t - t <= seconds:
                v += q
                a += p * q
        out[k] = (v, a)
    return out


def win60(wins: dict, now_t: float) -> dict:
    return _tick_window(wins, now_t, 60)


def win180(wins: dict, now_t: float) -> dict:
    return _tick_window(wins, now_t, 180)


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat(timespec="seconds")


def _tick(px: float) -> float:
    """미국 주식 호가 단위: $1 이상 1센트, 미만 0.01센트."""
    return 0.01 if px >= 1 else 0.0001


class Collector:
    def __init__(self, client, store: Store, calendar: SessionCalendar, cfg: CollectorConfig,
                 edgar_client: ed.EdgarClient | None = None,
                 clock=lambda: datetime.now(timezone.utc), dilution=None, fundamentals=None, news=None,
                 short=None, notifier=None, link=None, root_cfg=None):
        self.c, self.store, self.cal, self.cfg = client, store, calendar, cfg
        self.root_cfg = root_cfg          # 전체 Config (research.run() 이 collector/trading 양쪽 설정을 다 필요로 함)
        self._research_thread = None
        self._edgar_thread = None
        self.edgar = edgar_client
        self.dilution = dilution          # DilutionService: 공시 본문으로 희석 이벤트 판정
        self.fund = fundamentals          # Fundamentals: 급등주 희석 프로필·펌프 신호
        self.news = news                  # NewsClient: 보도자료 피드
        self.short = short                # ShortData: 공매도·대차·SSR·Reg SHO·거래정지
        self.notifier = notifier          # 급등 전조 알림 (텔레그램·웹훅)
        self.link = link                  # () -> 대시보드 외부 주소
        self._pre_thread = None
        self._arch_thread = None
        from pathlib import Path as _P
        from ..settings import Watcher
        self._settings = Watcher(str(_P(cfg.db_path).parent))   # 대시보드 설정 탭 (state/settings.json)
        self._pre_tried = None
        self._ev_last: dict = {}                  # (종목, 종류) → 마지막 이벤트 시각
        self._rank_prev: dict = {}                # 랭킹 종류 → {종목: 순위}
        self._rank_skip: tuple = (None, set())    # (기준일, 일봉 점수를 못 매긴 랭킹 종목)
        self._day_cache: dict = {}                # 종목 → (그날 시작, 그날 1분봉) — 가상 매매 VWAP 용
        self._fast_pc: tuple = (None, {})         # (기준일, 종목 → 전날 종가)
        self._fast_hot: tuple = (None, set())     # (기준일, 랭킹 훑기로 새로 잡은 종목) → 실시간 구독·1분 감시·가상 매매에 넣는다
        # 실시간 체결 (웹소켓)
        self._rt = None                           # TossStream (체결만)
        # 같은 웹소켓에서 호가 30종목도 받아 → 🧲 물량 흡수 판정 + state/ticks.db 기록
        from ..absorb import AbsorbTracker, TickLog
        self._absorb = AbsorbTracker()
        self._ticks = TickLog(_P(cfg.db_path).parent / "ticks.db")
        self._ab_fired: dict = {}                 # 종목 → 마지막 흡수 알림 시각 (30분에 한 번)
        self._dna: tuple = (None, [])              # (일봉 기준일, 🧬 급등 이력 감시 종목) — dna.py
        self._ticks_flush = 0.0
        self._rt_syms: set = set()                # 지금 구독할 종목
        self._rt_win: dict = {}                   # 종목 → deque[(초, 가격, 수량)] 최근 180초
        self._rt_min: dict = {}                   # 종목 → {분: 수량} 최근 40분 (평소 거래량)
        self._rt_seeded: set = set()              # 1분봉으로 평소 거래량을 채운 종목
        self._rt_fired: dict = {}                 # 종목 → 마지막 실시간 신호 시각(초)
        self._rt_shares: dict = {}
        self._depth_ring: dict = {}               # 종목별 최근 10호가 스냅샷 (급등 신호 때만 DB 로 저장)
        self._depth_cap: dict = {}                # 종목 → (저장 종료 시각, 종류, 신호 시각)
        self._rb_levels: dict = {}                # 며칠 전 급등주 → 그 뒤 최고가 (넘기 전에 접근·임박 알림)
        self._rb_sent: set = set()                # 오늘 보낸 (종목, 단계)
        self._rt_last: dict = {}                  # 종목 → 직전 체결가 (선을 아래에서 위로 넘는 순간만)
        self._rt_px: dict = {}
        self._rt_acc: dict = {}                   # 종목 → [3초 체결 수량, 3초 체결 대금] (flush 마다 비움)
        self._rt_flush = 0.0
        self._rt_dmin: dict = {}
        self._rt_wave: dict = {}
        self._keep_today: set = set()
        self._vopen: dict = {}                    # 종목 → [가상 포지션] (실시간 체결로 익절·손절·목표 근처 밀림 확인)
        self._vhi: dict = {}                      # 가상 포지션 id → 실시간 고점
        self._vorders: dict = {}                  # 종목 → [걸려 있는 가상 지정가 주문]
        import queue
        self._rt_q = queue.Queue()
        self._short_done: set[tuple[str, str]] = set()   # (종류, 날짜) 이미 받은 일별 파일
        self._seen_news: set[str] = set()
        self.clock = clock
        self.universe: dict[str, dict] = {}       # symbol -> {market, name, last}
        self.cik_to_symbol: dict[int, str] = {}
        self.watch: list[str] = []
        self.recent_filers: dict[str, datetime] = {}
        self._watch_seen: dict[str, datetime] = {}      # 종목 → 마지막으로 감시한 시각 (순환용)
        self._rotation: list[str] = []                  # 이번 순환 묶음
        self._rotation_at: datetime | None = None
        self._promoted: dict[str, datetime] = {}        # 급증·새 랭킹으로 감시에 올린 종목과 시각
        self._watch_buckets: dict[str, int] = {}        # 수급/새 수급/순환 칸 수 (상태 표시용)
        self._next: dict[str, datetime] = {}
        try:    # 재시작해도 휴장 중 과거 패턴 자동 갱신이 바로 다시 돌지 않도록, 지난 완료 시각을 파일에서 이어받는다
            last = datetime.fromisoformat(json.loads(self._research_marker().read_text(encoding="utf-8"))["last"])
            self._next["research_refresh"] = last + timedelta(days=cfg.research_refresh_days)
        except (OSError, ValueError, KeyError):
            pass
        self._last_session: tuple | None = None
        self._seen_accessions: set[str] = set()
        # 메인 루프 감시: 10/28 에 메인 틱이 9시간 동안 통째로 멈춰 state/market.db 에 현재가·호가·랭킹이
        # 한 줄도 안 쌓였는데(백그라운드 스레드는 계속 로그를 남겨서 겉보기엔 살아 있었다) 아무도 몰랐다.
        # 별도 스레드가 '마지막으로 틱이 끝난 시각'을 보고, 장중에 이만큼 멈추면 프로세스를 재시작한다.
        self._tick_ok_at = time.monotonic()
        self._stage = "start"
        self._trig = None                         # 트리거 순간 호가 로거 (연구용 기록 전용) — _tv_loop 에서 첫 스냅샷 때 만듦
        self._trig_warn = 0.0

    def _on(self, alert: str) -> bool:
        """설정 탭의 알림 켜기·끄기."""
        return bool(self._settings.get()["alerts"].get(alert, True))

    def _stock_name(self, sym: str, store=None) -> str:
        """메모리 유니버스 갱신 중 이름이 비면 영속 종목 정보로 보완한다."""
        name = (self.universe.get(sym) or {}).get("name") or ""
        if name:
            return name
        try:
            rows = (store or self.store).query(
                "SELECT name FROM stock_info WHERE symbol=? AND name IS NOT NULL AND name != ''", (sym,))
            return rows[0][0] if rows else ""
        except Exception:
            return ""

    def write_status(self, now: datetime, session: str) -> None:
        """설정 탭 '시스템 상태' 용: 웹소켓·구독·보유 (state/collector_status.json)."""
        from pathlib import Path
        rt = self._rt
        st = {"ts": iso(now), "session": session, "universe": len(self.universe),
              "ws": {"on": bool(rt), "connected": bool(rt and rt.connected), "healthy": bool(rt and rt.healthy),
                     "last_frame_sec": round(rt.clock() - rt.last_frame, 1) if rt and rt.last_frame else None,
                     "connects": rt.connects if rt else 0, "subscribed": len(rt.desired()) if rt else 0,
                     "error": rt.last_error if rt else "",
                     **({"tracked": len(getattr(rt, "_sub_trade", ())), "cache": len(rt.last), "frames": rt.frames,
                         "frames_by_session": dict(rt.sess_frames)} if hasattr(rt, "sess_frames") else {})},
              "watch": len(self.watch), "watch_buckets": dict(self._watch_buckets),
              "rt": len(self._rt_syms), "promoted": len(self._promoted),
              "open": sum(len(v) for v in self._vopen.values()),
              "orders": sum(len(v) for v in self._vorders.values()),
              "tv": self._tv_status(), "trig": self._trig.status() if self._trig else None}
        p = Path(self.cfg.db_path).parent / "collector_status.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        import os
        os.replace(tmp, p)

    def _mq(self, store=None):
        """sql → [dict] (알림 성과·브리핑·매물대 모듈용)."""
        db = (store or self.store).db

        def q(sql, args=()):
            cur = db.execute(sql, args)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        return q

    def _rq(self):
        """연구용 1분봉 보관본 (state/research.db) — 수집기 1분봉이 없는 알림의 감지가용."""
        import sqlite3
        from pathlib import Path
        from .store import ro_uri
        p = Path(self.cfg.db_path).parent / "research.db"
        if not p.exists():
            return None

        def q(sql, args=()):
            con = sqlite3.connect(ro_uri(str(p)), uri=True)
            try:
                cur = con.execute(sql, args)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, r)) for r in cur.fetchall()]
            finally:
                con.close()
        return q

    def send_briefing(self, now: datetime, trade_date) -> str | None:
        """03:45 ET (프리마켓 열기 15분 전) 한 번: 장 시작 전 브리핑. state/briefing.json 에도 남긴다 (대시보드)."""
        from pathlib import Path
        from .. import briefing
        t = now.astimezone(ET)
        if not (t.hour == 3 and 45 <= t.minute < 55) or getattr(self, "_brief_sent", None) == trade_date:
            return None
        self._brief_sent = trade_date
        b = briefing.build(self._mq(), self.cfg.db_path, self._rq(), now)
        if (b.get("model") or {}).get("kind") == "night":    # 실제로 보낸 후보·가격 기록 → 나중에 진짜 적중률
            try:
                from .. import rankmodel
                rankmodel.save_snap(self.cfg.db_path, b["date"], b.get("picks") or [])
            except (OSError, ValueError) as e:
                log.warning("브리핑 후보 기록 실패: %s", e)
        (Path(self.cfg.db_path).parent / "briefing.json").write_text(json.dumps(b, ensure_ascii=False), encoding="utf-8")
        txt = briefing.text(b)
        if self.notifier and self._on("briefing"):
            self.notifier.send(txt)
        log.info("장 시작 전 브리핑 보냄 (%s)", trade_date)
        return txt

    def send_perf(self, now: datetime, trade_date: str) -> str | None:
        """애프터장 마감 뒤: 그날 알림이 실제로 얼마나 갔나 (텔레그램)."""
        from .. import alertperf
        y, m, d = map(int, trade_date.split("-"))
        end = datetime(y, m, d, 20, tzinfo=ET).astimezone(timezone.utc)
        mq, rq = self._mq(), self._rq()
        rows = alertperf.rows(mq, rq, (end - timedelta(hours=24)).isoformat(), end.isoformat(), limit=2000, kinds=alertperf.ALL_KINDS)
        txt = alertperf.summary_text(rows, alertperf.stats(mq, rq, today=trade_date), trade_date)
        if txt and self.notifier and self._on("perf"):
            self.notifier.send(txt)
        log.info("알림 성과 요약 %s: %d건", trade_date, len(rows))
        return txt

    def write_account(self, now: datetime) -> None:
        """토스 실제 계좌 (보유·평가손익·매수 가능) → state/account.json (대시보드 '실제 계좌'). 계좌 권한이 없으면 조용히 멈춤."""
        import os
        from pathlib import Path
        if getattr(self, "_acct_off", False) or not hasattr(self.c, "holdings"):
            return
        try:
            h = self.c.holdings() or {}
        except Exception as e:
            self._acct_off = True
            log.warning("계좌 조회 안 됨 — 대시보드 실제 계좌 꺼짐: %s", e)
            return
        try:
            bp = self.c.buying_power("USD") or {}
        except Exception:
            bp = {}
        p = Path(self.cfg.db_path).parent / "account.json"
        tmp = p.with_suffix(".acct.tmp")
        tmp.write_text(json.dumps({"ts": iso(now), "holdings": h, "buying_power": bp}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)

    # ---------- 휴장 중 과거 패턴 자동 갱신 ----------
    def _research_marker(self):
        from pathlib import Path
        return Path(self.cfg.db_path).parent / "research_auto.json"

    def cleanup_db(self, now: datetime) -> None:
        """market.db 가 무한정 커지는 것을 막는다. prices/quotes/rankings/events 는 원시 데이터라 짧게,
        bars_1m 은 백테스트·signal-audit 재료라 길게 보관한다. 파일 크기 자체를 줄이는 VACUUM 은 무겁고
        쓰기를 막으므로 여기서는 하지 않는다 — 필요하면 수집기를 멈추고 `python -m pennybot vacuum-db`."""
        tick_cutoff = (now.date() - timedelta(days=self.cfg.db_retain_tick_days)).isoformat()
        bar_cutoff = (now.date() - timedelta(days=self.cfg.db_retain_bar_days)).isoformat()
        price_cutoff = (now.date() - timedelta(days=self.cfg.db_retain_price_days)).isoformat()
        counts = self.store.prune(tick_cutoff, bar_cutoff, price_cutoff)
        total = sum(counts.values())
        if total:
            log.info("DB 정리: %s (틱 기준 %s 이전, 1분봉 기준 %s 이전)", counts, tick_cutoff, bar_cutoff)

    def _maybe_research_refresh(self, now: datetime) -> None:
        """장이 닫혀 있을 때(주말 포함) 틈틈이 python -m pennybot research 를 다시 돌려 과거 급등주 패턴(분석 탭)을 최신화.
        research.db 를 archive_1m 과 동시에 쓰지 않도록, 그 스레드가 돌고 있으면 이번 주기는 건너뛴다 (다음 주기에 다시 시도)."""
        if not self.cfg.research_auto or not self.root_cfg:
            return
        if self._research_thread and self._research_thread.is_alive():
            return
        if self._arch_thread and self._arch_thread.is_alive():
            return
        if not self._due("research_refresh", now, timedelta(days=self.cfg.research_refresh_days)):
            return
        import threading
        self._research_thread = threading.Thread(target=self._run_research_refresh, daemon=True, name="research-refresh")
        self._research_thread.start()

    def _run_research_refresh(self) -> None:
        try:
            from .. import research
            log.info("휴장 중 과거 패턴 데이터 자동 갱신 시작")
            # 수집기·매매봇 몫(rate_share_other)을 넘지 않게, 장이 다시 열리면 중단 (받은 만큼은 캐시에 남아 다음 번에 이어받음)
            still_closed = lambda: self.cal.classify(self.clock())[1] != CLOSED
            rep = research.run(self.root_cfg, rate_share=self.root_cfg.toss.rate_share_other, should_stop=still_closed)
            self._research_marker().write_text(json.dumps({"last": iso(datetime.now(timezone.utc))}), encoding="utf-8")
            log.info("휴장 중 과거 패턴 데이터 자동 갱신 %s", "완료" if rep is not None else "중단 (장 재개, 다음 주기에 이어받음)")
        except Exception:
            log.exception("과거 패턴 데이터 자동 갱신 실패 (다음 주기에 다시 시도)")

    # ---------- 스케줄 ----------
    def _due(self, name: str, now: datetime, every: timedelta) -> bool:
        if now >= self._next.get(name, datetime.min.replace(tzinfo=timezone.utc)):
            self._next[name] = now + every
            return True
        return False

    def _run(self, name: str, fn, *args) -> None:
        self._stage = name
        try:
            fn(*args)
        except TossApiError as e:
            log.warning("%s 실패: %s", name, e)
        except (ConnectionError, TimeoutError, OSError) as e:      # SEC·FINRA 등 일시적인 네트워크 오류: 다음 주기에 다시
            log.warning("%s 실패 (네트워크): %s", name, str(e)[:160])
        except Exception as e:
            if type(e).__module__.startswith(("requests", "urllib3")):
                log.warning("%s 실패 (네트워크): %s", name, str(e)[:160])
            else:
                log.exception("%s 실패", name)

    def tick(self) -> None:
        now = self.clock()
        trade_date, session = self.cal.classify(now)
        c = self.cfg

        if self._due("universe", now, timedelta(hours=c.universe_refresh_hours)) or not self.universe:
            self._run("universe", self.refresh_universe, now)

        price_due = session != CLOSED and self._due("prices", now, timedelta(seconds=c.price_poll_seconds))
        if price_due and self.universe:
            self._run("prices", self.poll_prices, now, trade_date, session)

        if self._due("dna", now, timedelta(minutes=30)):
            self._run("dna", self.refresh_dna)
            self._run("miss", self.refresh_miss)
        if self._due("status", now, timedelta(seconds=15)):
            self._run("status", self.write_status, now, session)
        if c.db_cleanup and self._due("db_cleanup", now, timedelta(hours=24)):
            self._run("db_cleanup", self.cleanup_db, now)
        if self._due("account", now, timedelta(seconds=10 if session != CLOSED else 300)):
            self._run("account", self.write_account, now)
        if self._last_session is None:
            self._run("catch_up", self.catch_up_summaries)
            if c.vsignal:                                # 꺼져 있는 사이 애프터장 마감이 지나간 가상 포지션 정리
                # 휴장 중에 켜졌으면 애프터장 마감이 이미 지난 것 → 전부, 장중이면 20시간 넘은 것만
                self._run("vsignals_stale", self.check_vsignals, now, session, True, None if session == CLOSED else 20)
            self._run("filing_details", self.backfill_details)
        # 세션이 바뀌면: 직전 세션의 1분봉을 마저 받고, 애프터마켓이 끝났으면 요약
        cur = (trade_date, session)
        if self._last_session and cur != self._last_session:
            prev_date, prev_session = self._last_session
            log.info("세션 변경 %s/%s → %s/%s", prev_date, prev_session, trade_date, session)
            self._run("candles", self.sync_candles, now)
            if prev_session == AFTER and prev_date:
                self._run("summary", self.summarize, prev_date.isoformat())
            if prev_session == REGULAR and session == AFTER and c.archive_1m:
                self._run("archive", self.start_archive, trade_date)
            if prev_session == AFTER and c.vsignal:              # 애프터장이 끝나면 남은 가상 포지션 정리
                self._run("vsignals_eod", self.check_vsignals, now, session, True)
            if prev_session == AFTER and prev_date:
                self._run("perf", self.send_perf, now, prev_date.isoformat())
        self._last_session = cur

        if self.edgar and self._due("edgar", now, timedelta(minutes=c.edgar_poll_minutes)):
            self._schedule_edgar(now)
        if self.news and self._due("news", now, timedelta(minutes=c.news_poll_minutes)):
            self._run("news", self.poll_news, now)
        if self.short and c.short_data:      # 휴장 중에도 (일별 파일은 장 마감 뒤에 나온다)
            if self._due("short_daily", now, timedelta(minutes=c.short_daily_poll_minutes)):
                self._run("short_daily", self.poll_short_daily, now)
            if self._due("borrow", now, timedelta(minutes=c.borrow_poll_minutes)):
                self._run("borrow", self.poll_borrow, now)
            if self._due("halts", now, timedelta(minutes=c.halts_poll_minutes)):
                self._run("halts", self.poll_halts)
        if c.precursor:
            self._run("precursor_daily", self.ensure_precursor_daily, trade_date, session)
            if self._due("rank_model", now, timedelta(hours=1)):
                self._run("rank_model", self.ensure_rank_model, now)
            if c.pre_open_watch and session == DAY:
                self._run("pre_open", self.pre_open_watch, now, trade_date)
                self._run("day_open", self.day_open_watch, now, trade_date)
            if session == DAY:
                self._run("briefing", self.send_briefing, now, trade_date)
            if session in (DAY, PRE, REGULAR) and self._due("precursor_live", now, timedelta(seconds=60)):
                self._run("precursor_live", self.poll_precursor_live, now, trade_date, session)
            if session == AFTER and self._due("after_movers", now, timedelta(minutes=2)):
                self._run("after_movers", self.poll_after_movers, now, trade_date)
        if session == CLOSED:
            self._maybe_research_refresh(now)
            return
        # 애프터마켓도 1분마다 (11/03 MERC: 애프터에 터졌는데 10분 간격이라 순위 변화를 늦게/못 봄). CLOSED 는 위에서 이미 빠짐.
        tv = getattr(self, "_tv", None)               # 트레이딩뷰가 살아 있으면 순위 편입을 10초마다 (기록·감시 재선정은 1분마다)
        tv_live = bool(tv and time.time() - tv[0] < 30 and tv[1])
        every = timedelta(seconds=min(10, c.ranking_poll_live_seconds) if tv_live else c.ranking_poll_live_seconds)
        if self._due("rankings", now, every):
            self._rank_wrote = True
            self._run("rankings", self.poll_rankings, now, trade_date, session)
            if getattr(self, "_rank_wrote", True):
                self._run("watch", self.select_watch, now, trade_date)
                self._run("steady_flow", self.poll_steady_flow, now, trade_date, session)
        if price_due:
            if c.vsignal:
                self._run("vsignals", self.check_vsignals, now, session)
                if session == DAY:
                    self._run("model_picks", self.model_picks, now)
            self._run("night_cands", self.night_cands, now)
        if self._due("orderbook", now, timedelta(seconds=c.orderbook_poll_seconds)):
            self._run("orderbook", self.poll_orderbooks, now, trade_date, session)
        if self._due("candles", now, timedelta(minutes=c.candle_sync_minutes)):
            self._run("candles", self.sync_candles, now)

    def run(self, sleep=time.sleep) -> None:
        log.info("수집기 시작 (DB=%s)", self.cfg.db_path)
        import threading
        if getattr(self.cfg, "stall_restart_minutes", 0):
            threading.Thread(target=self._stall_watch, name="stall-watchdog", daemon=True).start()
        if self.cfg.fast_scan_seconds and self.cfg.precursor:
            threading.Thread(target=self._fast_loop, name="rank-scan", daemon=True).start()
        if getattr(self.cfg, "price_sweep_seconds", 0) and self.cfg.precursor:
            threading.Thread(target=self._sweep_loop, name="price-sweep", daemon=True).start()
        if getattr(self.cfg, "tv_scan_seconds", 0) and self.cfg.precursor:
            from .. import tvscan
            self._tvs = tvscan.from_env()
            if self._tvs:
                threading.Thread(target=self._tv_loop, name="tv-scan", daemon=True).start()
                log.info("트레이딩뷰 스크리너 켜짐 (%g초마다 전 종목 1분·5분봉 거래대금)", self.cfg.tv_scan_seconds)
        if self.cfg.realtime_alerts and self.cfg.precursor:
            from .. import stream
            if stream.available():
                # 한 연결에 구독 100건: 체결 70종목 + 호가 30종목(맨 앞 = 가장 활발한 종목). 토스는 같은 키로 연결을 2개 열면
                # 서로 끊어 버린다(2026-11-05 확인: 둘 다 몇 초마다 '서버가 연결을 닫음').
                books = getattr(self.cfg, "rt_book_symbols", 30)
                mk = getattr(self.c, "make_stream", None)         # 11/17: LS 클라이언트면 LS 웹소켓 (전 종목 캐시 + 감시 종목 콜백)
                self._rt = (mk(channels=("trade",), on_trade=self._on_trade, on_book=self._on_book, book_max=books) if mk else
                            stream.TossStream(self.c, None, channels=("trade",), on_trade=self._on_trade,
                                              on_book=self._on_book, book_max=books)).start()
                threading.Thread(target=self._rt_worker, name="rt-alert", daemon=True).start()
                log.info("실시간 체결 알림 켜짐 (웹소켓, 체결 최대 %d종목 + 호가 %d종목 → 물량 흡수·ticks.db)",
                         self._rt.max_symbols, books)
            else:
                log.warning("websocket-client 패키지가 없어 실시간 알림 없이 1분 확인만 씁니다")
        import faulthandler
        _fh = open(Path(self.cfg.db_path).parent / "logs" / "stall_trace.txt", "w", encoding="utf-8")   # 11/17: 틱이 안 끝날 때 어디서 막혔는지 남김
        while True:
            faulthandler.cancel_dump_traceback_later()
            faulthandler.dump_traceback_later(150, repeat=False, file=_fh)
            try:
                self.tick()
            except Exception:
                log.exception("수집 틱 실패 (계속 진행)")
            self._tick_ok_at = time.monotonic()
            sleep(max(1.0, 5 - (time.time() % 5)))

    def stall_reason(self, now_mono: float, session: str) -> str | None:
        """메인 틱이 오래 끝나지 않았으면 사유. 휴장 중에도 메인 틱 자체는 몇 초 안에 돌아와야 하므로
        (오래 걸리는 과거 패턴 갱신은 별도 스레드에서 돈다) 휴장이라고 면제하지 않고 기준만 2배로 준다."""
        base = (getattr(self.cfg, "stall_restart_minutes", 0) or 0) * 60
        if base <= 0:
            return None
        limit = base * 2 if session == CLOSED else base
        idle = now_mono - self._tick_ok_at
        if idle < limit:
            return None
        return f"{session} 중 메인 루프 {idle / 60:.0f}분 무응답 (마지막 단계: {self._stage})"

    def _stall_watch(self, sleep=time.sleep) -> None:
        import os
        while True:
            sleep(30)
            try:
                session = self.cal.classify(self.clock())[1]
            except Exception:
                session = CLOSED
            why = self.stall_reason(time.monotonic(), session)
            if not why:
                continue
            log.error("수집기 멈춤 — %s → 프로세스 재시작", why)
            try:
                if self.notifier:
                    from ..trading import messages as msg
                    self.notifier.send(msg.warn("수집기 멈춤 → 자동 재시작", why,
                                                "30초 뒤 수집기가 다시 켜집니다 (run_forever)"))
            except Exception:
                log.exception("수집기 멈춤 알림 실패")
            os._exit(1)                                  # run_forever.bat 이 30초 뒤 다시 켠다

    # ---------- 작업 ----------
    def _universe_filter(self, uni: dict, now: datetime) -> dict:
        """시가총액 상한·20일 평균 거래대금 하한 (설정 universe_max_mcap · universe_min_adv, 0 = 끔).
        11/12 (9~11월 일봉): 시총 $5억↓ 만 남기면 목록 −27% 인데 +30% 급등주 96%·+100% 100% 남음 (큰 종목은 거의 안 터짐).
        평균 거래대금으로 거르면 급등주도 같은 비율로 빠져서(조용하다 터지는 종목) $2.5만 으로 거래 거의 없는 것만 뺀다.
        모르는 값(발행주식·일봉 없음)은 남기고, 최근 30일 안에 급등한 종목은 기준과 상관없이 남긴다 (오르고 빠진 종목도 계속 감시)."""
        try:
            s = self._settings.get()
            max_mc, min_adv = float(s.get("universe_max_mcap") or 0), float(s.get("universe_min_adv") or 0)
        except Exception:
            return uni
        if not uni or (not max_mc and not min_adv):
            return uni
        try:
            shares = dict(self.store.query("SELECT symbol, shares FROM stock_info WHERE shares > 0"))
            ds = [r[0] for r in self.store.query("SELECT DISTINCT d FROM daily_bars ORDER BY d DESC LIMIT 20")]
            adv = dict(self.store.query("SELECT symbol, AVG(close * volume) FROM daily_bars WHERE d >= ? GROUP BY symbol",
                                        (ds[-1],))) if ds else {}
            since = (now - timedelta(days=30)).date().isoformat()
            keep = {r[0] for r in self.store.query("SELECT DISTINCT symbol FROM runners WHERE trade_date >= ?", (since,))}
        except Exception as e:
            log.warning("유니버스 거래대금·시총 거르기 실패 (거르지 않음): %s", e)
            return uni
        out, cut_mc, cut_adv = {}, 0, 0
        for sym, v in uni.items():
            if sym not in keep:
                mc = shares.get(sym) and shares[sym] * v["last"]
                if max_mc and mc and mc > max_mc:
                    cut_mc += 1
                    continue
                a = adv.get(sym)
                if min_adv and a is not None and a < min_adv:
                    cut_adv += 1
                    continue
            out[sym] = v
        log.info("유니버스 거르기: 시총 $%.0fM 초과 %d · 20일 평균 거래대금 $%.0fK 미만 %d 제외 → %d종목",
                 max_mc / 1e6, cut_mc, min_adv / 1e3, cut_adv, len(out))
        return out

    def _rotation_pool(self, picked) -> list[str]:
        low = getattr(self, "_lowpri", None) or set()    # 뒷순위(시총 큼·평소 거래 없음)는 순환 감시에서 뺀다
        nc = set(getattr(self, "_ncands", None) or [])  # 11/15: 오늘 급등 후보는 뒷순위여도 넣음
        return [s for s in self.universe if s not in picked and (s not in low or s in nc)]

    def refresh_universe(self, now: datetime) -> None:
        listed: dict[str, dict] = {}
        for market in self.cfg.markets:
            for s in self.c.stocks_all(market) or []:
                listed[s["symbol"]] = {"market": market, "name": s.get("name", "")}
        self._listed = listed                            # 순위에 새로 뜬 종목을 감시 목록에 바로 넣을 때 쓴다 (poll_rankings)
        prices = {p["symbol"]: float(p["lastPrice"]) for p in self.c.prices(sorted(listed))}
        self.universe = {sym: {**info, "last": prices[sym]} for sym, info in listed.items()
                         if sym in prices and self.cfg.min_price <= prices[sym] <= self.cfg.max_price}
        # 11/12: 거르기에 걸린 종목도 훑기(현재가)는 계속 본다 — 안 보면 갑자기 깨어날 때 놓침. 대신 '뒷순위'(순환 감시 제외,
        # 훑기는 전날 대비 +10%↑ 일 때만). 매매 엔진이 읽는 저장본(universe 표)엔 거른 것만.
        kept = self._universe_filter(self.universe, now)
        self._lowpri = set(self.universe) - set(kept)
        snap = now.date().isoformat()
        self.store.put_universe([{"snapshot_date": snap, "symbol": s, "market": v["market"],
                                  "name": v["name"], "last": v["last"]} for s, v in kept.items()])
        if self.edgar:
            for r in self.edgar.ticker_map():
                t = str(r.get("ticker", "")).upper()
                if t in self.universe:
                    self.cik_to_symbol[int(r["cik"])] = t
        log.info("유니버스 %d종목 (상장 %d 중 $%.2f~$%.2f)", len(self.universe), len(listed),
                 self.cfg.min_price, self.cfg.max_price)
        try:
            info = self.c.stocks(sorted(self.universe)) or []
            self.store.put_stock_info([{"symbol": s["symbol"], "name": s.get("name"),
                                        "shares": float(s["sharesOutstanding"]) if s.get("sharesOutstanding") else None,
                                        "list_date": s.get("listDate"), "updated": snap} for s in info])
            log.info("종목 정보(발행주식) %d종목", len(info))
        except Exception as e:
            log.warning("종목 정보 실패: %s", e)

    def _event_due(self, now: datetime, sym: str, kind: str) -> bool:
        last = self._ev_last.get((sym, kind))
        return not last or (now - last).total_seconds() >= 600

    def _event(self, now: datetime, sym: str, kind: str, text: str, value: float | None = None, store=None) -> None:
        """대시보드 '방금 일어난 일' 피드. 같은 종목·종류는 10분에 한 번만.
        store: 실시간 스레드(_rt_worker)에서 부르는 경로(거래 터짐·재가속·고점 접근)는 그 스레드 전용 연결을 넘겨야 한다 —
        sqlite3 연결은 만든 스레드에서만 쓸 수 있어서, self.store(메인 스레드 연결)를 그대로 쓰면 ProgrammingError 가 나고
        _rt_worker 의 바깥 try/except 에 조용히 먹혀 버린다 (대시보드엔 안 뜨는데 텔레그램은 정상 도착하는 이유)."""
        key = (sym, kind)
        last = self._ev_last.get(key)
        if last and (now - last).total_seconds() < 600:
            return
        self._ev_last[key] = now
        if kind in ("spike_start", "burst"):
            self._depth_dump(sym, now, kind, store)
        (store or self.store).put_events([{"ts": iso(now), "symbol": sym, "kind": kind, "text": text, "value": value}])
        from ..alertperf import ALL_KINDS
        if kind in ALL_KINDS and kind not in ("breakout", "burst", "approach", "bottom_bounce"):
            # breakout 은 A1 이 아니라 전용 B1(_b1_order, 자기 신호)로 간다.
            # burst(거래 터짐)는 매매 안 하기로 함 — 연구(pennybot-burst-trigger-study-1102)에서 따라 사면 순손해(승률 42%·−3.3%).
            # approach(이전 고점 접근)도 매매 안 함 — 12/02 모의매매 실측 8건 승률 25%·평균 −28.8%(고점 바로 밑에서 눌려 손절까지 감).
            # bottom_bounce(바닥 반등)도 매매 안 함 — 12/02 모의매매 실측 18건 승률 28%·평균 −3.9%.
            # 대시보드 피드·텔레그램 알림은 그대로, A1 모의 주문만 안 낸다.
            try:
                self._a1_order(now, sym, kind, store or self.store)
            except Exception as e:                      # 가상 전략 실패가 알림·피드를 막지 않게
                log.debug("A1 주문 실패 %s: %s", sym, e)

    def _a1_order(self, now: datetime, sym: str, kind: str, store) -> None:
        """전략A(알림 지정가): 종목·거래일마다 **첫 알림**의 가격보다 dip% 아래에 지정가, minutes 분 안에 닿지 않으면 취소.
        체결·정리는 check_vsignals/_a1_tick 이 한다. 매매 봇의 alert_limit 전략이 이 ORDER 행을 읽어 모의 주문을 낸다."""
        from ..alertperf import LABELS, trade_day
        from ..vstrat import STRATEGIES
        st = STRATEGIES["A1"]
        if "A1" not in self.cfg.vsignal_strategies or not self._settings.get()["strategies"].get("A1", True):
            return
        d0 = trade_day(now)
        if store.query("SELECT 1 FROM vsignals WHERE symbol=? AND d0=? AND strat='A1'", (sym, d0)):
            return
        px = None
        qn = getattr(self.c, "quote_now", None)
        if qn:                                           # 알림가는 LS 시세(g3101) 지금 값 — 10초 지난 트레이딩뷰 값이 아님
            q = qn(sym, ttl=2.0)
            px = (q or {}).get("price") or None
        px = px or self._last_price(sym, None)
        if not px:
            return
        session = self.cal.classify(now)[1]
        dip = st.get("dip_by_session", {}).get(session, st["dip"])      # 데이마켓은 −5% (얇은 시장이라 깊게 눌렸다 오름)
        limit = px * (1 - dip / 100)
        wait = f"{st['minutes']}분"
        if session in st.get("hold_until_session_end", ()):                  # 세션이 끝나는 한국 시각까지 (예: 데이마켓 18:00)
            end = self.cal.next_change(now)
            if end:
                wait = end.astimezone(timezone(timedelta(hours=9))).strftime("%H:%M") + "까지"
        reason = f"{LABELS.get(kind, kind)} 알림가 {px:.4g} → −{dip}% 지정가 {wait}"
        with store.db:
            c = store.db.execute(
                "INSERT INTO vsignals (symbol, d0, opened, session, entry, score, reason, status, high, low, last, tp, sl, strat) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sym, d0, iso(now), session, limit, 0, reason, "ORDER", limit, limit, px, st["tp"], st["sl"], "A1"))
        log.info("A1 알림 지정가 주문 %s $%.4g (알림가 %.4g)", sym, limit, px)      # 알림이 많아서 주문 메시지는 안 보냄 (체결·정리만)

    def _b1_order(self, now: datetime, sym: str, price: float) -> None:
        """B1(고점 돌파, 외부 신호 재현): 타봇 전용 신호(precursor.breakout_signal) 전용 — A1(우리 알림 전체 공통 재현)과
        엄연히 다른 전략. 신호가 −5% 지정가 3분, 체결되면 익절 +30%·손절 −30%·2시간 뒤 무조건 정리. 그 봇 실제 규칙 그대로
        (research/REPORT_타봇_신호_분석_1116.md §2~3), A1(SWING, 보유기한 무제한)과 달리 기한을 그대로 강제 청산한다."""
        from ..alertperf import trade_day
        from ..vstrat import STRATEGIES
        st = STRATEGIES["B1"]
        if "B1" not in self.cfg.vsignal_strategies or not self._settings.get()["strategies"].get("B1", True):
            return
        d0 = trade_day(now)
        if self.store.query("SELECT 1 FROM vsignals WHERE symbol=? AND d0=? AND strat='B1'", (sym, d0)):
            return
        limit = price * (1 - st["dip"] / 100)
        reason = f"고점 돌파 신호가 {price:.4g} → −{st['dip']}% 지정가 {st['minutes']}분"
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO vsignals (symbol, d0, opened, session, entry, score, reason, status, high, low, last, tp, sl, strat) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sym, d0, iso(now), self.cal.classify(now)[1], limit, 0, reason, "ORDER", limit, limit, price,
                 st["tp"], st["sl"], "B1"))
        log.info("B1 돌파매수 주문 %s $%.4g (신호가 %.4g)", sym, limit, price)

    def poll_prices(self, now: datetime, trade_date, session: str) -> None:
        # '1분새 급등' 비교 기준 = 약 1분 전 가격 (조회 주기가 20초여도 1분 변화로 판단)
        hist = getattr(self, "_px_hist", None)
        if hist is None:
            hist = self._px_hist = []
        hist.append((now, {s: v.get("last") for s, v in self.universe.items()}))   # 이번 조회 직전 가격
        old = [h for h in hist if (now - h[0]).total_seconds() >= 40]
        prev = old[-1][1] if old else hist[0][1]
        del hist[:max(0, len(old) - 1)]                  # 기준 하나만 남기고 정리
        rows = []
        tt = getattr(self, "_trade_ts", None)
        if tt is None:
            tt = self._trade_ts = {}
        # LS 웹소켓 체결이 비는 애프터 후반에는 상위 거래 종목의 REST 현재가를 직접 확인한다.
        rest_syms = set((getattr(self, "_tv_hot", None) or [])[:4]) if (
            session == AFTER and now.astimezone(ET).hour >= 17 and hasattr(self.c, "quote_now")) else set()
        prices = self.c.prices(sorted(self.universe), rest_symbols=rest_syms) if rest_syms else self.c.prices(sorted(self.universe))
        for p in prices:
            rows.append({"symbol": p["symbol"], "ts": iso(now), "trade_date": trade_date.isoformat(),
                         "session": session, "last": float(p["lastPrice"]), "price_ts": p.get("timestamp")})
            if p.get("timestamp"):
                tt[p["symbol"]] = p["timestamp"]           # 마지막 체결 시각 → 안 바뀌면 1분봉 다시 안 받음
            if p["symbol"] in self.universe:
                self.universe[p["symbol"]]["last"] = float(p["lastPrice"])
        self.store.put_prices(rows)
        if rest_syms:
            self.store.put_price_now([{"symbol": r["symbol"], "ts": r["ts"], "last": r["last"]}
                                      for r in rows if r["symbol"] in rest_syms])
        from ..trading.strategies import SESSION_KO
        if session in (PRE, REGULAR):
            self._pc_refresh()
            for r in rows:                              # 메모리 비교만 — 넘은 종목만 큐로 (API·알림은 실시간 작업 스레드)
                if self._slow_cross(trade_date, r["symbol"], r["last"], prev.get(r["symbol"])):
                    self._rt_q.put(("slow", r["symbol"], r["last"], trade_date, session))
        for r in rows:
            a = prev.get(r["symbol"])
            if a and a >= 0.05 and r["last"]:            # 11/07: 0.2→0.05 (RBNE $0.14 +130% 를 아예 못 봄)
                chg = (r["last"] / a - 1) * 100
                kind = "spike_up" if chg >= 4 else "spike_dn" if chg <= -7 else None
                if not kind or not self._event_due(now, r["symbol"], kind):
                    continue
                vol = ""
                try:                                  # 그 순간 1분봉 거래량·거래대금 (이벤트 날 때만 조회)
                    cs = (self.c.candles(r["symbol"], "1m", 3) or {}).get("candles", [])
                    v = sum(float(cd["volume"]) for cd in cs[:2])
                    d = sum(float(cd["volume"]) * float(cd["closePrice"]) for cd in cs[:2])
                except Exception:
                    continue
                if d < self.cfg.spike_min_dollar:
                    self._ev_last[(r["symbol"], kind)] = now      # 얇은 체결로 튄 것 → 10분 동안 다시 안 봄
                    continue
                from ..trading.messages import money_s, qty_s
                vol = f" · 2분 거래량 {qty_s(v)}주 ({money_s(d)})"
                word = "급등" if kind == "spike_up" else "급락"
                name = (self.universe.get(r["symbol"]) or {}).get("name") or ""
                self._event(now, r["symbol"], kind,
                            f"{'⚡' if kind == 'spike_up' else '▼'} {r['symbol']} {name} 1분새 {chg:+.1f}% {word} ${r['last']:.4g}"
                            f" · {SESSION_KO.get(session, session)}{vol}", chg)
                if kind == "spike_up":
                    self._promote(r["symbol"], now)
                    self._watch_now([r["symbol"]])
                    self._spike_start_alert(now, session, r["symbol"], r["last"], chg, d)
        if session in (DAY, PRE):
            self._ignition_scan(now, trade_date, session, rows, prev)

    # 🔥 데이·프리 점화 (2026-11-08) — 기준은 precursor.IGN_*. 하루 상위 종목 중 데이·이른 프리에 점화한 것(OMH·VIVK·SDA)은
    # 기존 알림이 166~806분 늦었다. 전 종목 현재가(20초 조회)로 그날 저점을 따라가다 +10% 넘고 1분 +2%↑ 면 1분봉으로 확인.
    IGN_POLL_UP = 2.0

    def _ignition_scan(self, now, trade_date, session, rows, prev) -> None:
        from ..precursor import IGN_MAX_PX, IGN_UP_PCT
        st = getattr(self, "_ign", None)
        if st is None or st[0] != trade_date:
            st = self._ign = (trade_date, {}, set(), {})      # (거래일, 조회 저점, 판정 끝난 종목, 다음 확인 시각)
        _, low, done, nxt = st
        for r in rows:
            s, p = r["symbol"], r["last"]
            if not p or s in done:
                continue
            lo = low.get(s)
            if lo is None or p < lo:
                low[s] = p
                continue
            a = prev.get(s)
            if p >= IGN_MAX_PX or p < lo * (1 + IGN_UP_PCT / 100) or not a or (p / a - 1) * 100 < self.IGN_POLL_UP:
                continue
            if s in nxt and nxt[s] > now:
                continue
            nxt[s] = now + timedelta(minutes=2)
            try:
                self._ignition_check(now, trade_date, session, s)
            except Exception as e:
                log.debug("점화 확인 실패 %s: %s", s, e)

    def _ignition_check(self, now, trade_date, session, sym) -> bool:
        """1분봉으로 그날 첫 점화를 찾아 최근 3분 안이고 기준을 넘으면 알림. 점화를 찾으면 결과와 상관없이 그날 판정 끝."""
        from ..precursor import day_ignition, ignition_ok, ignition_text
        from ..trading.strategies import SESSION_KO
        b = self.cal.bounds(trade_date, DAY)
        start = iso(b[0]) if b else iso(now - timedelta(hours=12))
        cs = (self.c.candles(sym, "1m", 200) or {}).get("candles", [])
        recent = sorted((iso(datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00"))), float(cd["openPrice"]),
                         float(cd["highPrice"]), float(cd["lowPrice"]), float(cd["closePrice"]), float(cd["volume"]))
                        for cd in cs)
        today = self._day_bars(sym, [x for x in recent if x[0] >= start], start)
        ig = day_ignition(today)
        if not ig:
            return False                                  # 조회 저점이 실제보다 높았던 것 — 2분 뒤 다시
        st = getattr(self, "_ign", None)
        if st and st[0] == trade_date:
            st[2].add(sym)
        if ig["k"] < len(today) - 3 or not ignition_ok(ig, session):
            return False                                  # 이미 지난 점화(늦음)거나 기준 미달
        pc = self._prev_close(sym)
        sh = (self.store.query("SELECT shares FROM stock_info WHERE symbol=?", (sym,)) or [[None]])[0][0]
        chg = (ig["price"] / pc - 1) * 100 if pc else None
        self._event(now, sym, "ignition", f"🔥 {sym} 데이·프리 점화 ${ig['price']:.4g} (저점 대비 +{(ig['price'] / ig['low'] - 1) * 100:.0f}%"
                    f" · 1분봉 +{ig['body']:.1f}% · 누적 ${ig['cum'] / 1e3:.0f}K)", chg)
        self._watch_now([sym])
        if self.notifier and self._on("ignition"):
            self._gsend(sym, ig["price"], ignition_text(sym, (self.universe.get(sym) or {}).get("name"), ig, pc,
                                             SESSION_KO.get(session, session), sh))
        log.info("데이·프리 점화 %s $%.4g 저점 $%.4g 몸통 %+.1f%% 누적 $%.0f", sym, ig["price"], ig["low"], ig["body"], ig["cum"])
        return True

    # 🚀 급등 시작 (2026-11-07): '1분새 +4%' 기록(spike_up) 중 아직 전날 대비 +10% 전이고 거래가 붙은 것만 알림.
    # 10/26~11/06 spike_up 첫 건 검증 — 2분 대금 $20만↑: 1시간 안 +10% 먼저 44%·−5% 먼저 17% (앞 50/17, 뒤 40/17),
    # 주식 2천만↓ + $5만↑: 43/24 (앞 38/28, 뒤 47/21). 그날 +30% 감 9~15% (평소 1.1%). 놓친 급등주 상당수가 이 기록만 있고 알림이 없었음.
    SPIKE_MAX_CHG = 10.0
    SPIKE_MIN_DOLLAR = 2e5
    SPIKE_SMALL_SHARES = 2e7
    SPIKE_SMALL_DOLLAR = 5e4

    def _pc_refresh(self) -> None:
        """전날 종가 표 갱신 — 메인 스레드에서만, 10분에 한 번 '최근 일봉 날짜'(MAX(d), 0.1초)를 물어 바뀌었으면 다시 읽음.
        (2026-11-09: 종목마다 MAX(d) 를 물어 프리·정규장 가격 폴링 한 바퀴가 4분 → 메인 루프가 멈춘 것처럼 됨)"""
        t = time.monotonic()
        dq = getattr(self, "_pc_d0", None)
        if dq and t - dq[1] < 600 and getattr(self, "_pc_cache", None):
            return
        d0 = (self.store.query("SELECT MAX(d) FROM daily_bars") or [[None]])[0][0]
        self._pc_d0 = (d0, t)
        c = getattr(self, "_pc_cache", None)
        if not c or c[0] != d0:
            self._pc_cache = (d0, dict(self.store.query("SELECT symbol, close FROM daily_bars WHERE d=? AND close>0", (d0,))))

    def _prev_close(self, sym: str) -> float | None:
        """메모리 표만 본다 (DB 안 씀 — 웹소켓·실시간 작업 스레드에서도 부름). 표가 아직 없으면 메인 스레드에서만 채움."""
        c = getattr(self, "_pc_cache", None)
        if not c:
            import threading
            if threading.current_thread() is not threading.main_thread():
                return None
            self._pc_refresh()
            c = self._pc_cache
        return c[1].get(sym)

    def _spike_start_alert(self, now, session, sym, price, chg1, dollar2) -> bool:
        pc = self._prev_close(sym)
        if not pc or not price:
            return False
        day_chg = (price / pc - 1) * 100
        sh = self._rt_shares.get(sym) or (self.store.query("SELECT shares FROM stock_info WHERE symbol=?", (sym,)) or [[None]])[0][0]
        small = bool(sh and sh <= self.SPIKE_SMALL_SHARES)
        if day_chg >= self.SPIKE_MAX_CHG or not (dollar2 >= self.SPIKE_MIN_DOLLAR or (small and dollar2 >= self.SPIKE_SMALL_DOLLAR)):
            return False
        sent = getattr(self, "_spike_sent", None)
        if sent is None:
            sent = self._spike_sent = {}
        if sent.get(sym) == now.date():
            return False
        sent[sym] = now.date()
        from ..trading.messages import money_s
        from ..trading.strategies import SESSION_KO
        name = (self.universe.get(sym) or {}).get("name") or ""
        self._event(now, sym, "spike_start", f"🚀 {sym} 급등 시작 1분 {chg1:+.1f}% (전날 대비 {day_chg:+.1f}%) 2분 {money_s(dollar2)}", day_chg)
        if self.notifier and self._on("spike_start"):
            self._gsend(sym, price, "\n".join([
                f"🚀 급등 시작 · {sym}" + (f"({name})" if name else "") + f" · {SESSION_KO.get(session, session)}",
                f"💵 ${price:.4g} · 1분 {chg1:+.1f}% · 전날 대비 {day_chg:+.1f}% · 2분 거래대금 {money_s(dollar2)}"
                + (f" · 주식 {sh / 1e6:.1f}M" if sh else ""),
                "아직 +10% 전 — 이런 순간 1시간 안 +10% 먼저 44% · −5% 먼저 17% (11/07 검증, 표본 9거래일). 매수 신호 아님"]))
        log.info("급등 시작 %s 1분 %+.1f%% 전날 대비 %+.1f%% 2분 $%.0f", sym, chg1, day_chg, dollar2)
        return True

    # 🐢 천천히 오름 (2026-11-07): 1분 급등 없이 하루 종일 올라 급등 알림에 안 걸리는 종목(DNUT·ANGI 등) 놓침 방지.
    # 프리·정규장에 전날 대비 +20% 를 처음 넘는 순간, 직전 1분 변화 +4% 미만(급등 아님) · 오늘 누적 대금 $100만↑.
    # 10/20~11/06 검증: 그날 +30% 23% (평소 1.1%) · 그 자리 매수는 +10% 먼저 15% / −7% 먼저 12% = 본전 → 감시용, 매수 신호 아님.
    SLOW_CHG = 20.0
    SLOW_MIN_DOLLAR = 1e6

    def _slow_climb_check(self, now, trade_date, session, sym, last, prev1) -> bool:
        """넘는 순간 판단 + 확인을 한 번에 (테스트·동기 호출용). 수집기는 둘을 나눠 쓴다."""
        return self._slow_cross(trade_date, sym, last, prev1) and self._slow_confirm(now, trade_date, session, sym, last, None)

    def _slow_cross(self, trade_date, sym, last, prev1) -> bool:
        """전날 대비 +20% 를 '지금 처음' 넘었나 — 메모리만 본다 (DB·API 없음). 가격 폴링(전 종목 20초)과
        웹소켓 체결(구독 종목, 즉시) 양쪽에서 부르므로 하루 한 번 판단은 잠금으로 지킨다."""
        pc = self._prev_close(sym)
        if not pc or not last or last < pc * (1 + self.SLOW_CHG / 100):
            return False
        lk = getattr(self, "_slow_lock", None)
        if lk is None:
            import threading
            lk = self._slow_lock = threading.Lock()
        with lk:
            sent = getattr(self, "_slow_sent", None)
            if sent is None:
                sent = self._slow_sent = {}
            if sent.get(sym) == trade_date:
                return False
            sent[sym] = trade_date                       # 오늘은 한 번만 판단 (넘은 첫 순간)
        if not prev1 or prev1 >= pc * (1 + self.SLOW_CHG / 100):
            return False                                 # 이미 넘어 있던 것(재시작 직후 등)은 '넘는 순간'이 아님
        if (last / prev1 - 1) * 100 >= 4:
            return False                                 # 1분 급등으로 넘은 것 = 급등 알림 쪽
        return True

    def _slow_confirm(self, now, trade_date, session, sym, last, store=None) -> bool:
        """넘은 종목만: 오늘 거래대금 $100만↑ 인지 1분봉으로 확인하고 알림 (실시간 작업 스레드에서)."""
        pc = self._prev_close(sym)
        if not pc:
            return False
        b = self.cal.bounds(trade_date, DAY)
        start = b[0] if b else now - timedelta(hours=12)
        try:
            cs = (self.c.candles(sym, "1m", 500) or {}).get("candles", [])
        except Exception:
            return False
        dol = sum(float(cd["volume"]) * float(cd["closePrice"]) for cd in cs
                  if datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00")) > start)
        if dol < self.SLOW_MIN_DOLLAR:
            return False
        from ..trading.messages import money_s
        from ..trading.strategies import SESSION_KO
        chg = (last / pc - 1) * 100
        name = (self.universe.get(sym) or {}).get("name") or ""
        self._event(now, sym, "slow_climb", f"🐢 {sym} 천천히 오름 {chg:+.0f}% (오늘 {money_s(dol)})", chg, store=store)
        self._watch_now([sym], store=store)
        if self.notifier and self._on("slow_climb"):
            self._gsend(sym, last, "\n".join([
                f"🐢 천천히 오름 · {sym}" + (f"({name})" if name else "") + f" · {SESSION_KO.get(session, session)}",
                f"💵 ${last:.4g} · 전날 대비 {chg:+.0f}% · 오늘 거래대금 {money_s(dol)} · 1분 급등 없이 꾸준히 올라옴",
                "이런 종목 그날 +30% 23% (평소 1.1%) · 지금 사면 +10% 먼저 15% / −7% 먼저 12% (본전). 감시용, 매수 신호 아님"]))
        log.info("천천히 오름 %s %+.0f%% 대금 $%.0f", sym, chg, dol)
        return True

    def poll_after_movers(self, now: datetime, trade_date) -> None:
        """애프터마켓은 거래가 천천히 쌓여서 1분 급등(spike_up, +4%) 기준엔 잘 안 걸린다 — 정규장 종가 대비
        누적으로 after_move_pct% 이상 움직였으면 하루 한 번 따로 잡는다 (early20 의 애프터마켓 버전)."""
        d0 = trade_date.isoformat()
        rows = self.store.query("""
            WITH latest AS (
              SELECT p.symbol, p.last FROM prices p
              JOIN (SELECT symbol, MAX(ts) AS ts FROM prices WHERE session='AFTER' AND trade_date=? GROUP BY symbol) m
                ON p.symbol=m.symbol AND p.ts=m.ts),
            reg AS (
              SELECT p.symbol, p.last FROM prices p
              JOIN (SELECT symbol, MAX(ts) AS ts FROM prices WHERE session='REGULAR' AND trade_date=? GROUP BY symbol) m
                ON p.symbol=m.symbol AND p.ts=m.ts)
            SELECT l.symbol, r.last, l.last FROM latest l JOIN reg r ON l.symbol=r.symbol WHERE r.last > 0
        """, (d0, d0))
        start = d0 + "T00:00:00"
        for sym, reg_close, last in rows:
            chg = (last / reg_close - 1) * 100
            if abs(chg) < self.cfg.after_move_pct:
                continue
            if self.store.query("SELECT 1 FROM events WHERE symbol=? AND kind='after_move' AND ts>=?", (sym, start)):
                continue
            # 11/07: 알림은 +20%↑ 오른 것만 (하루 ~77건 → ~3건). 10/26~11/06: 내림 알림 다음날 +30% 3% · +10~20% 14% · +20%↑ 39%
            if chg >= AFTER_MOVE_ALERT_PCT and self.notifier and self._on("after_move"):
                from ..precursor import after_move_text
                self._gsend(sym, last, after_move_text(sym, (self.universe.get(sym) or {}).get("name"), chg, last))
            self._event(now, sym, "after_move", f"🌆 {sym} 애프터마켓 누적 {chg:+.1f}% (정규장 종가 대비)", chg)

    DEPTH_RING = 45                                   # 급등 직전 몇 번의 호가 스냅샷을 들고 있을지 (1분 간격 ≈ 45분)
    DEPTH_AFTER_S = 600                               # 급등 뒤 10분은 계속 저장 (벽이 사라지는지)

    def _depth_note(self, sym: str, now: datetime, trade_date, session: str, bids: list, asks: list) -> None:
        """10호가(잔량 있는 칸만)를 종목별 링에 쌓고, 급등 뒤 10분 안이면 같이 저장한다. 평소엔 DB 에 쓰지 않는다."""
        b = [[float(x["price"]), float(x["volume"])] for x in bids if float(x.get("volume") or 0) > 0]
        a = [[float(x["price"]), float(x["volume"])] for x in asks if float(x.get("volume") or 0) > 0]
        if not b and not a:
            return
        snap = (iso(now), trade_date.isoformat(), session, json.dumps({"b": b, "a": a}, separators=(",", ":")))
        ring = self._depth_ring.setdefault(sym, deque(maxlen=self.DEPTH_RING))
        ring.append(snap)
        cap = self._depth_cap.get(sym)
        if cap:
            if now.timestamp() > cap[0]:
                self._depth_cap.pop(sym, None)
            else:
                self.store.put_depth_pre([{"symbol": sym, "ts": snap[0], "trade_date": snap[1], "session": snap[2],
                                           "kind": cap[1], "event_ts": cap[2], "depth": snap[3]}])

    def _depth_dump(self, sym: str, now: datetime, kind: str, store=None) -> None:
        """급등 신호가 난 순간: 직전 링을 전부 저장하고 이후 10분 저장을 켠다 (이벤트 스레드에서도 부르므로 예외는 삼킨다)."""
        try:
            ring = self._depth_ring.get(sym)
            if not ring:
                return
            ev = iso(now)
            (store or self.store).put_depth_pre([{"symbol": sym, "ts": t, "trade_date": d, "session": ss, "kind": kind,
                                                  "event_ts": ev, "depth": dp} for t, d, ss, dp in list(ring)])
            self._depth_cap[sym] = (now.timestamp() + self.DEPTH_AFTER_S, kind, ev)
        except Exception as e:
            log.debug("호가 급등 전 저장 실패 %s: %s", sym, e)

    def poll_orderbooks(self, now: datetime, trade_date, session: str) -> None:
        rows = []
        for sym in self.watch:
            try:
                ob = self.c.orderbook(sym)
            except TossApiError as e:
                log.debug("호가 실패 %s: %s", sym, e)
                continue
            bids, asks = ob.get("bids") or [], ob.get("asks") or []
            rows.append({
                "symbol": sym, "ts": iso(now), "trade_date": trade_date.isoformat(), "session": session,
                "bid": float(bids[0]["price"]) if bids else None,
                "bid_size": float(bids[0]["volume"]) if bids else None,
                "ask": float(asks[0]["price"]) if asks else None,
                "ask_size": float(asks[0]["volume"]) if asks else None,
                "levels": min(len(bids), len(asks)), "book_ts": ob.get("timestamp"),
            })
            self._depth_note(sym, now, trade_date, session, bids, asks)
        self.store.put_quotes(rows)

    def poll_rankings(self, now: datetime, trade_date, session: str) -> None:
        rows = []
        tvsnap = None                       # 트레이딩뷰 전 종목(시장 전체) 스냅샷이 30초 안이면 순위 원천으로 (구독 2,600 밖 급등주도 잡힘)
        tv = getattr(self, "_tv", None)
        if tv and time.time() - tv[0] < 30 and tv[1]:
            tvsnap = tv[1]
        for type_, duration in RANKINGS:
            res = (self._rank_results(type_, now, tvsnap, tv_only_first=True) or [{}])[0]
            for r in res.get("rankings", []):
                pr = r.get("price") or {}
                rows.append({
                    "ts": iso(now), "trade_date": trade_date.isoformat(), "session": session,
                    "type": type_, "duration": duration, "rank": r["rank"], "symbol": r["symbol"],
                    "last": float(pr.get("lastPrice") or 0), "base": float(pr.get("basePrice") or 0),
                    "change_rate": float(pr["changeRate"]) if pr.get("changeRate") is not None else None,
                    "volume": float(r.get("tradingVolume") or 0), "amount": float(r.get("tradingAmount") or 0),
                    "ranked_at": res.get("rankedAt"),
                })
        src = "트레이딩뷰" if tvsnap is not None else ("LS 순위(g3112)" if (hasattr(self.c, "rank_items") and self.c.rank_items("MARKET_TRADING_AMOUNT")) else "웹소켓 캐시")
        prev_src = getattr(self, "_rank_src", None)
        self._rank_src = src
        if prev_src and prev_src != src and self.notifier:
            self.notifier.send(f"🔀 순위 원천이 바뀌었어요: {prev_src} → {src}" + ("\n(트레이딩뷰가 끊겨 LS 순위로 대신 보는 중)" if prev_src == "트레이딩뷰" else ""),
                               key="rank_src", every=300)
        last_w = getattr(self, "_rank_write_t", 0.0)
        if tvsnap is not None and time.time() - last_w < 55:
            self._rank_wrote = False                  # 10초 주기 중간 회차: 편입만 하고 DB 기록·순위 변동 알림·감시 재선정은 건너뜀
            self._admit_from_rankings(rows, now)
            return
        self._rank_write_t = time.time()
        self.store.put_rankings(rows)
        self._admit_from_rankings(rows, now)
        names = {"MARKET_TRADING_AMOUNT": "시장 거래대금", "TOSS_SECURITIES_TRADING_AMOUNT": "토스 거래대금",
                 "MARKET_TRADING_VOLUME": "시장 거래량", "TOSS_SECURITIES_TRADING_VOLUME": "토스 거래량",
                 "TOP_GAINERS": "급등률", "TOP_LOSERS": "급락률", "TURNOVER": "회전율", "LS_POPULAR": "LS 인기"}
        cur: dict[str, dict[str, int]] = {}
        for r in rows:
            if r["symbol"] in self.universe:               # 페니주 유니버스만 (대형주 순위 변화는 소음)
                cur.setdefault(r["type"], {})[r["symbol"]] = r["rank"]
        for typ, ranks in cur.items():
            before = self._rank_prev.get(typ)
            if before is not None and typ != "TOP_LOSERS":
                for sym, rk in ranks.items():
                    old_rk = before.get(sym)
                    if rk <= 10 and (old_rk is None or old_rk - rk >= 3):
                        moved = f"{old_rk}→{rk}위" if old_rk else f"{rk}위 신규 진입"
                        nm = (self.universe.get(sym) or {}).get("name") or ""
                        self._event(now, sym, f"rank:{typ}", f"📈 {sym} {nm} {names.get(typ, typ)} {moved}".replace("  ", " "), rk)
            self._rank_prev[typ] = ranks

    def _rank_results(self, type_: str, now: datetime, tvsnap, tv_only_first: bool = False) -> list[dict]:
        """한 순위 종류의 원천별 결과들: 트레이딩뷰 스냅샷(전 종목) → LS 시장 전체 순위(g3112) → (둘 다 없으면) 웹소켓 캐시.
        초소형주만: 시총이 universe_max_mcap($5억)을 넘는 종목은 뺀다. LS 순위는 시총을 shareprc(천 달러)로 준다."""
        out = []
        if tvsnap is not None:
            out.append(self._tv_rankings(tvsnap, type_, now))
        if not (tvsnap is not None and tv_only_first and type_ != "LS_POPULAR"):
            items = self.c.rank_items(type_) if hasattr(self.c, "rank_items") else None
            if items:
                try:
                    max_mc = float(self._settings.get().get("universe_max_mcap") or 0)
                except Exception:
                    max_mc = 0.0
                if max_mc:
                    items = [x for x in items if not (x.get("mcapK") and x["mcapK"] * 1000 > max_mc)]
                out.append({"rankings": [dict(x, rank=i) for i, x in enumerate(items, 1)], "rankedAt": now.isoformat()})
        if not out and type_ != "TURNOVER":
            out.append(self.c.rankings(type_, "realtime") or {})
        return out

    def _tv_rankings(self, snap: dict, type_: str, now: datetime, count: int = 100) -> dict:
        """트레이딩뷰 스냅샷 → 토스 순위 모양 ({rankings: [...]}). 거래대금=현재가×세션 누적 거래량(USD), 등락률은 비율."""
        if type_.startswith("TOSS_") or type_ == "LS_POPULAR":
            return {"rankings": []}                      # 토스 전용 순위는 없음 (시장 순위와 중복) · 인기 순위는 LS 에만 있음
        key = {"MARKET_TRADING_AMOUNT": lambda d: d["px"] * (d.get("vol") or 0),
               "MARKET_TRADING_VOLUME": lambda d: d.get("vol") or 0,
               "TOP_GAINERS": lambda d: d.get("chg") if d.get("chg") is not None else -1e9,
               "TOP_LOSERS": lambda d: -(d.get("chg") if d.get("chg") is not None else 1e9),
               # 회전율 ≈ 하루 거래대금 ÷ 시총 (트레이딩뷰엔 발행주식이 없어 시총으로)
               "TURNOVER": lambda d: (d["px"] * (d.get("vol") or 0) / d["mcap"]) if d.get("mcap") else 0.0}.get(type_)
        if not key:
            return {"rankings": []}
        items = []
        try:                                             # 초소형주만: 시총이 universe_max_mcap($5억) 넘는 종목은 순위에서 미리 뺀다 (시총 모르면 둠)
            max_mc = float(self._settings.get().get("universe_max_mcap") or 0)
        except Exception:
            max_mc = 0.0
        if max_mc:
            snap = {k: v for k, v in snap.items() if not (v.get("mcap") and v["mcap"] > max_mc)}
        top = sorted(snap.items(), key=lambda kv: -key(kv[1]))[:count]
        for i, (sym, d) in enumerate(top, 1):
            chg = d.get("chg") or 0.0
            items.append({"rank": i, "symbol": sym, "tradingVolume": d.get("vol") or 0,
                          "tradingAmount": d["px"] * (d.get("vol") or 0),
                          "price": {"lastPrice": d["px"], "basePrice": round(d["px"] / (1 + chg / 100), 4) if chg > -99 else d["px"],
                                    "changeRate": chg / 100.0}})
        return {"rankings": items, "rankedAt": now.isoformat()}

    def _admit_from_rankings(self, rows: list[dict], now: datetime) -> None:
        """감시 목록(유니버스)은 몇 시간에 한 번만 새로 만들어서, 그 사이에 새로 뜬 종목은 놓친다
        (11/03 MERC: 전날 $0.126 → $0.37, 급등률 순위 2~7위였는데 목록에 없어 알림 0건). 가격대가 아니라 **조건**으로 넣는다:
        급등률·거래량·거래대금 순위(급락률 제외)에서 admit_rank_max 위 안에 든 상장 종목이고 현재가가 수집 가격대 안이면
        바로 목록에 넣는다 — 이후 감시·실시간 구독·알림이 다 같이 따라온다. 순위는 1분마다(애프터 포함) 갱신된다."""
        listed = getattr(self, "_listed", None) or {}
        new = {}
        for r in rows:
            s = r["symbol"]
            if s in self.universe or s in new or s not in listed:
                continue
            if r.get("type") in ("TOP_LOSERS", "LS_POPULAR") or (r.get("rank") or 0) > self.cfg.admit_rank_max:
                continue
            if self.cfg.min_price <= (r["last"] or 0) <= self.cfg.max_price:
                new[s] = {**listed[s], "last": r["last"]}
        if not new:
            return
        try:                                             # 발행주식 먼저 → 시총 상한(universe_max_mcap)을 순위 편입에도 똑같이 (11/12)
            info = self.c.stocks(sorted(new)) or []
            self.store.put_stock_info([{"symbol": s["symbol"], "name": s.get("name"),
                                        "shares": float(s["sharesOutstanding"]) if s.get("sharesOutstanding") else None,
                                        "list_date": s.get("listDate"), "updated": now.date().isoformat()} for s in info])
        except Exception as e:
            log.warning("새 편입 종목 정보 실패: %s", e)
        try:
            max_mc = float(self._settings.get().get("universe_max_mcap") or 0)
        except Exception:
            max_mc = 0.0
        if max_mc:
            shares = dict(self.store.query("SELECT symbol, shares FROM stock_info WHERE shares > 0"))
            since = (now - timedelta(days=30)).date().isoformat()
            keep = {r[0] for r in self.store.query("SELECT DISTINCT symbol FROM runners WHERE trade_date >= ?", (since,))}
            big = [s for s, v in new.items() if s not in keep and shares.get(s) and shares[s] * (v["last"] or 0) > max_mc]
            if big:                                      # 빼지 않고 뒷순위로 (훑기는 계속, 전날 대비 +10%↑ 일 때만 잡음)
                self._lowpri = (getattr(self, "_lowpri", None) or set()) | set(big)
                log.info("순위 편입 뒷순위 (시총 $%.0fM 초과) %d종목: %s", max_mc / 1e6, len(big), ", ".join(sorted(big)[:12]))
        self.universe.update(new)
        log.info("순위에서 감시 목록에 새로 편입 %d종목: %s", len(new), ", ".join(sorted(new)[:12]))

    def poll_steady_flow(self, now: datetime, trade_date, session: str) -> None:
        """한 번에 크게 안 터지고 계속 거래가 붙는 종목('사부작사부작') — poll_rankings 가 이미 채우는
        거래대금 랭킹 기록을 재사용해서 판단한다 (API 호출 추가 없음). 숫자는 백테스트 전 초안."""
        from ..precursor import alert_buttons, steady_text
        from ..trading.strategies import SESSION_KO
        c = self.cfg
        since = iso(now - timedelta(hours=c.steady_window_hours))
        total = self.store.query(
            "SELECT COUNT(DISTINCT ts) FROM rankings WHERE ts>=? AND type IN "
            "('MARKET_TRADING_AMOUNT','TOSS_SECURITIES_TRADING_AMOUNT')", (since,))
        total = total[0][0] if total else 0
        if total < c.steady_min_polls:
            return
        rows = self.store.query(
            """SELECT symbol, COUNT(DISTINCT ts) AS n FROM rankings WHERE ts>=? AND rank<=? AND type IN
               ('MARKET_TRADING_AMOUNT','TOSS_SECURITIES_TRADING_AMOUNT') GROUP BY symbol""",
            (since, c.steady_rank_cutoff))
        cool = iso(now - timedelta(hours=c.steady_cooldown_hours))
        for sym, n in rows:
            if sym not in self.universe or n / total < c.steady_min_ratio:
                continue
            if self.store.query("SELECT 1 FROM events WHERE symbol=? AND kind='steady' AND ts>=?", (sym, cool)):
                continue
            price = (self.universe.get(sym) or {}).get("last")
            pc = self.store.query("SELECT close FROM runners WHERE symbol=? ORDER BY trade_date DESC LIMIT 1", (sym,))
            chg = (price / pc[0][0] - 1) * 100 if price and pc and pc[0][0] else None
            self._event(now, sym, "steady",
                        f"🫧 {sym} 꾸준히 거래 붙음 ({c.steady_window_hours:.0f}시간 중 {n}/{total}회 거래대금 상위 {c.steady_rank_cutoff}위)", chg)
            log.info("지속 관심 %s (%d/%d회 거래대금 상위 %d위)", sym, n, total, c.steady_rank_cutoff)
            if self.notifier and self._on("steady"):
                link = None
                try:
                    link = self.link() if self.link else None
                except Exception:
                    pass
                nm = (self.universe.get(sym) or {}).get("name")
                self.notifier.send(steady_text(sym, nm, price, chg, n, total, c.steady_window_hours,
                                               SESSION_KO.get(session, session)),
                                   buttons=alert_buttons(sym, link))

    def _promote(self, sym: str, now: datetime) -> None:
        """급증 종목을 감시 목록에 올린다."""
        if sym not in self.universe:
            return
        self._promoted[sym] = now
        cutoff = now - timedelta(minutes=self.cfg.watch_promote_minutes)
        self._promoted = {s: t for s, t in self._promoted.items() if t >= cutoff}
        limit = max(self.cfg.watch_flow_slots * 2, 20)
        if len(self._promoted) > limit:
            keep = sorted(self._promoted.items(), key=lambda kv: kv[1], reverse=True)[:limit]
            self._promoted = dict(keep)

    def select_watch(self, now: datetime, trade_date) -> None:
        """감시 목록: 거래대금·거래량·회전율 상위 + 새 수급 + 순환. 등락률은 쓰지 않는다."""
        c = self.cfg
        size = c.watch_size
        # 11/19: 거래대금·회전율·거래량·급상승 순위와 트레이딩뷰 스크리너 핫 종목을 번갈아 섞은 후보 (ETF·워런트는 유니버스에 없고,
        # 순위 표는 시총 상한 안의 종목만이라 걸러 나면 100개 안쪽이다). 이걸 칸 수로 자르지 않고 전부 감시한다.
        lists: dict[str, list[str]] = {}
        for typ, sym, _rk in self.store.query(
                "SELECT type, symbol, rank FROM rankings WHERE ts=(SELECT MAX(ts) FROM rankings) "
                "AND type IN ('MARKET_TRADING_AMOUNT','TURNOVER','MARKET_TRADING_VOLUME','TOP_GAINERS') ORDER BY type, rank"):
            if sym in self.universe:
                lists.setdefault(typ, []).append(sym)
        order = [lists.get("MARKET_TRADING_AMOUNT", []), lists.get("TURNOVER", []),
                 [x for x in (getattr(self, "_tv_hot", None) or []) if x in self.universe],
                 lists.get("MARKET_TRADING_VOLUME", []), lists.get("TOP_GAINERS", [])]       # LS 인기(관심도)는 점수에 안 섞는다
        mixed: list[str] = []
        for k in range(max((len(x) for x in order), default=0)):
            for lst in order:
                if k < len(lst) and lst[k] not in mixed:
                    mixed.append(lst[k])
        # 수급이 빠진 종목은 다시 뺀다 (실시간 구독 칸 `_rt_set` 과 같은 규칙): 목록에 든 지 2분이 지났는데 최근 5분 거래대금이
        # 세션 기준(sweep_min_dollar)에도 못 미치면 제외 — 트레이딩뷰 5분봉 거래대금 또는 웹소켓 5분 대금 중 큰 쪽. 두 정보가 다 없으면 둔다.
        min_d = self._sweep_min_dollar(now)
        tvc = getattr(self, "_tv", None)
        d5 = {k: (v.get("d5") or 0) for k, v in tvc[1].items()} if tvc and time.time() - tvc[0] < 30 and tvc[1] else {}
        mnow = int(time.time() // 60)
        dmin = getattr(self, "_rt_dmin", None) or {}
        since = self.__dict__.setdefault("_rank_since", {})
        keep: list[str] = []
        for sym in mixed:
            t0 = since.setdefault(sym, now)
            act = sum(v for k, v in (dmin.get(sym) or {}).items() if k >= mnow - 4)
            if (now - t0).total_seconds() < 120 or max(d5.get(sym, 0), act) >= min_d or (not d5 and sym not in dmin):
                keep.append(sym)
        for sym in [x for x in since if x not in set(mixed)]:
            del since[sym]
        mixed = keep
        flow_reserve = max(0, min(c.watch_flow_slots, size))
        rank_cap = max(0, min(max(len(mixed), c.watch_rank_slots), size - flow_reserve)) if mixed else max(0, min(c.watch_rank_slots, size))
        flow_cap = max(0, min(c.watch_flow_slots, size - rank_cap))
        rot_cap = max(0, min(max(c.watch_rotation_slots, size - rank_cap - flow_cap), size - rank_cap - flow_cap))
        caps = {"rank": rank_cap, "flow": flow_cap, "rotation": rot_cap}
        picked: list[str] = []
        buckets = {"rank": 0, "flow": 0, "rotation": 0}

        def add(sym: str, bucket: str) -> bool:
            if sym not in self.universe or sym in picked or len(picked) >= size:
                return False
            if buckets[bucket] >= caps[bucket]:
                return False
            picked.append(sym)
            buckets[bucket] += 1
            return True

        filing_cut = now - timedelta(minutes=c.watch_filing_minutes)
        fresh = [s for s, t in sorted(self.recent_filers.items(), key=lambda kv: kv[1], reverse=True)
                 if t >= filing_cut]
        promoted = [s for s, _ in sorted(self._promoted.items(), key=lambda kv: kv[1], reverse=True)]
        for sym in fresh + promoted:
            add(sym, "flow")

        shares = dict(self.store.query("SELECT symbol, shares FROM stock_info WHERE shares > 0"))
        rows = self.store.query("""
            SELECT symbol, MIN(rank) AS rank, MAX(amount) AS amount, MAX(volume) AS volume
            FROM rankings WHERE ts=(SELECT MAX(ts) FROM rankings)
            GROUP BY symbol""")
        ranked = []
        for sym, rank, amount, volume in rows:
            if sym not in self.universe:
                continue
            turnover = (volume / shares[sym] * 100) if shares.get(sym) and volume else 0.0
            ranked.append((amount or 0, turnover, volume or 0, -(rank or 10**9), sym))
        ranked.sort(reverse=True)
        for sym in mixed:
            if buckets["rank"] >= rank_cap:
                break
            add(sym, "rank")
        for _, _, _, _, sym in ranked:                   # 모자라면 기존처럼 거래대금 큰 순으로 채움
            if buckets["rank"] >= rank_cap:
                break
            add(sym, "rank")

        flow_cut = now - timedelta(minutes=c.watch_flow_minutes)
        events = self.store.query(
            "SELECT symbol, MAX(ts) AS t FROM events "
            "WHERE kind IN ('burst','spike_up','steady','flow2','after_move','precursor','reaccel','approach') "
            "AND ts >= ? GROUP BY symbol ORDER BY t DESC", (iso(flow_cut),))
        for sym, _ in events:
            if buckets["flow"] >= flow_cap:
                break
            add(sym, "flow")

        epoch = datetime.min.replace(tzinfo=timezone.utc)
        due = self._rotation_at is None or (now - self._rotation_at) >= timedelta(minutes=c.watch_rotation_minutes)
        if due or not self._rotation:
            pool = self._rotation_pool(picked)
            seen_key = lambda s: (self._watch_seen.get(s, epoch), s)
            # 11/15: 순환 칸 중 NCAND_ROT 칸은 오늘 급등 후보(일봉 모델 상위 200)가 오래 안 본 순으로 돌아가며 씀 (~70분에 한 바퀴)
            nc = set(getattr(self, "_ncands", None) or [])
            first = sorted((s for s in pool if s in nc), key=seen_key)[:min(self.NCAND_ROT, rot_cap)]
            fs = set(first)
            self._rotation = (first + sorted((s for s in pool if s not in fs), key=seen_key))[:max(rot_cap * 2, rot_cap)]
            self._rotation_at = now
        for sym in self._rotation:
            if buckets["rotation"] >= rot_cap:
                break
            add(sym, "rotation")
        if buckets["rotation"] < rot_cap:
            pool = self._rotation_pool(picked)
            pool.sort(key=lambda s: (self._watch_seen.get(s, epoch), s))
            for sym in pool:
                if buckets["rotation"] >= rot_cap:
                    break
                add(sym, "rotation")

        for sym in picked:
            self._watch_seen[sym] = now
        self.watch = picked
        self._watch_buckets = buckets
        log.info("감시 종목 %d개 (수급 %d · 새 수급 %d · 순환 %d)",
                 len(picked), buckets["rank"], buckets["flow"], buckets["rotation"])

    def _rt_covers(self, sym: str) -> bool:
        """이 종목을 지금 웹소켓 체결로 보고 있나 (연결 살아 있고 구독 칸 안)."""
        return bool(self._rt and self._rt.healthy and sym in self._rt_syms)

    _SKIP = object()
    CS_REFRESH_SECONDS = 600     # 체결이 없어도 이 간격으로는 한 번 새로 받음 (혹시 놓친 체결 대비)

    def _candles_if_traded(self, sym: str):
        """1분봉 200개. 지난번 받은 뒤로 체결이 없으면(현재가 체결 시각·웹소켓 체결 그대로) 토스에 안 묻고 _SKIP.
        (11/07: 데이마켓에 차트 한도 초과 3,693번 → 1분 감시가 90~100초에 한 바퀴. 거래 없는 종목까지 매분 200봉씩 받았음)
        실패하면 None."""
        cache = getattr(self, "_cs_cache", None)
        if cache is None:
            cache = self._cs_cache = {}
        sig = ((getattr(self, "_trade_ts", None) or {}).get(sym), (getattr(self, "_rt_tick_t", None) or {}).get(sym))
        hit = cache.get(sym)
        if hit and sig[0] and hit[0] == sig and time.time() - hit[1] < self.CS_REFRESH_SECONDS:
            return self._SKIP
        try:
            cs = (self.c.candles(sym, "1m", 200) or {}).get("candles", [])
        except Exception as e:
            log.debug("전조 1분봉 실패 %s: %s", sym, e)
            return None
        cache[sym] = (sig, time.time(), cs)
        return cs

    def sync_candles(self, now: datetime) -> None:
        counts: dict[str, int] = {}
        for sym in self.watch:
            last = self.store.latest_bar_ts(sym)
            before, rows = None, []
            for _ in range(MAX_CANDLE_PAGES):
                res = self.c.candles(sym, "1m", 200, before) or {}
                page = res.get("candles", [])
                stop = False
                for cd in page:
                    end = datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00"))
                    ts = iso(end)
                    if last and ts <= last:
                        stop = True
                        break
                    # 1분봉 timestamp 는 봉 종료 시각 → 봉 중간 시각으로 세션 판정
                    d, sess = self.cal.classify(end - timedelta(seconds=30))
                    counts[sess] = counts.get(sess, 0) + 1
                    rows.append({"symbol": sym, "ts": ts, "trade_date": d.isoformat() if d else None,
                                 "session": sess, "open": float(cd["openPrice"]), "high": float(cd["highPrice"]),
                                 "low": float(cd["lowPrice"]), "close": float(cd["closePrice"]),
                                 "volume": float(cd["volume"])})
                before = res.get("nextBefore")
                if stop or not before or not page or (not last and len(rows) >= 1440):
                    break
            self.store.put_bars(rows)
        if counts:
            # 토스 1분봉에 데이·프리·애프터 봉이 들어 있는지 여기서 바로 드러난다
            log.info("1분봉 동기화: 세션별 봉 수 %s", counts)

    def _schedule_edgar(self, now: datetime) -> None:
        import threading
        if self._edgar_thread and self._edgar_thread.is_alive():
            return

        def worker():
            store = None
            try:
                store = Store(self.cfg.db_path)
                self.poll_edgar(now, store)
            except Exception:
                log.exception("edgar background poll failed")
            finally:
                if store is not None:
                    store.db.close()

        self._edgar_thread = threading.Thread(target=worker, name="edgar-poll", daemon=True)
        self._edgar_thread.start()

    def poll_edgar(self, now: datetime, store: Store | None = None) -> None:
        store = store or self.store
        rows = []
        for form in EDGAR_FORMS:
            for f in self.edgar.current(form):
                if f["accession"] in self._seen_accessions:
                    continue
                sym = self.cik_to_symbol.get(f["cik"])
                # Form 4 는 Issuer(회사) 행만, 그 외는 Filer 행만 의미가 있다
                if not sym or f["role"] not in ("Issuer", "Filer", "Subject"):
                    continue
                self._seen_accessions.add(f["accession"])
                d, sess = self.cal.classify(f["accepted"])
                # 피드에는 8-K 항목·Form 4 금액·본문이 없어서 submissions 와 원문에서 보충한다
                detail = self._lookup(f["cik"], f["accession"])
                buy, info = None, {}
                if f["form"] == "4" and detail:
                    from ..filing_detail import form4
                    xml = self._safe(lambda: self.edgar.form4_xml(f["cik"], detail))
                    if xml:
                        buy = ed.insider_buy_usd(xml)
                        info = form4(xml)
                evs = []
                if detail and f["form"] != "4":
                    if self.dilution:
                        evs = self._safe(lambda: self.dilution._events_for(f["cik"], detail)) or []
                        info = self.dilution.detail_for(f["accession"]) or {}
                    else:
                        evs = classify(detail.form, detail.items, "", detail.filed, detail.accession)
                    if not info and detail.items:
                        from ..filing_detail import extract
                        info = extract(detail.form, detail.items, "")
                if f["form"] == "SCHEDULE 13D":           # 정정(13D/A)은 빼고 첫 취득 보고만 (정정은 검증에서 효과 없음)
                    from ..dilution import Event
                    evs.append(Event("LARGE_HOLDER", 0, f["form"], f["accepted"].date(), f["accession"]))
                direction = (1 if sum(e.direction for e in evs) > 0 else -1 if sum(e.direction for e in evs) < 0
                             else 0) if evs else (1 if buy and buy > 0 else 0)
                rows.append({"accession": f["accession"], "cik": f["cik"], "symbol": sym, "form": f["form"],
                             "items": detail.items if detail else "", "accepted": iso(f["accepted"]),
                             "trade_date": d.isoformat() if d else None, "session": sess,
                             "insider_buy_usd": buy, "events": ",".join(sorted({e.kind for e in evs})),
                             "direction": direction,
                             "amount": max((e.amount or 0 for e in evs), default=0) or None,
                             "detail": json.dumps(info, ensure_ascii=False) if info else None})
                self.recent_filers[sym] = now
        if rows:
            store.put_filings(rows)
            from ..filing_detail import EVENT_KO, summary
            for r in rows:
                evs = [k for k in (r["events"] or "").split(",") if k]
                key = [k for k in evs if k in FEED_EVENTS]
                insider = r["form"] == "4" and (r["insider_buy_usd"] or 0) >= 10000
                if not key and not insider:
                    continue                      # 등록 효력·S-3 제출·일반 8-K 같은 형식적인 공시는 피드에 안 띄운다
                if now - datetime.fromisoformat(r["accepted"]) > timedelta(hours=3):
                    continue                      # 재시작 직후 몰려 들어오는 지난 공시는 저장만
                tag = "▲호재" if r["direction"] > 0 else "▼악재" if r["direction"] < 0 else ""
                what = "내부자 장내 매수" if insider and not key else ", ".join(EVENT_KO.get(k, k) for k in key)
                info = json.loads(r["detail"]) if r.get("detail") else {}
                detail = summary(r["form"], info, (self.universe.get(r["symbol"]) or {}).get("last"))
                name = (self.universe.get(r["symbol"]) or {}).get("name") or ""
                self._event(now, r["symbol"], "filing",
                            f"📰 {r['symbol']} {name} {what} {tag}".replace("  ", " ").strip() + (f" · {detail}" if detail else ""),
                            r["direction"], store=store)
            log.info("새 공시 %d건 (유니버스 종목)", len(rows))

    def poll_news(self, now: datetime) -> None:
        from ..news import classify_news, item_id, tickers
        rows = []
        for src, it in self.news.fetch():
            nid = item_id(src, it)
            if nid in self._seen_news:
                continue
            self._seen_news.add(nid)
            syms = {t for t in tickers(f"{it.title} {it.summary}") if t in self.universe}
            if not syms:
                continue
            evs = classify_news(it.title, it.summary, it.published.date())
            d, sess = self.cal.classify(it.published)
            direction = sum(e.direction for e in evs)
            for sym in syms:
                rows.append({"id": nid, "symbol": sym, "source": src, "title": it.title[:300], "url": it.url,
                             "published": iso(it.published), "trade_date": d.isoformat() if d else None,
                             "session": sess, "events": ",".join(sorted({e.kind for e in evs})),
                             "direction": (direction > 0) - (direction < 0)})
                self.recent_filers[sym] = now
        if rows:
            self.store.put_news(rows)
            log.info("새 보도자료 %d건 (유니버스 종목)", len(rows))

    # ---------- 급등 전조 ----------
    def _expected_d0(self, trade_date, session):
        """전조 일봉 점수의 기준일: 장 마감 전(데이·프리·정규)이면 전 영업일, 마감 뒤면 그날."""
        if trade_date is None:
            return None
        if session in (DAY, PRE, REGULAR):
            days = [d for d, day in self.cal.days.items() if d < trade_date and REGULAR in day.sessions]
            if days:
                return max(days)
            d = trade_date - timedelta(days=1)
            while d.weekday() >= 5:
                d -= timedelta(days=1)
            return d
        return trade_date

    def start_archive(self, trade_date) -> None:
        """정규장이 끝나면 백그라운드로: 오늘 장중 감시·가상 매매한 종목의 하루치 1분봉(데이마켓~정규장)을 research.db 에 저장.
        이미 받은 날은 건너뛴다 (bars_1m_done 'full:<날짜>')."""
        if self._arch_thread and self._arch_thread.is_alive():
            return
        d0 = self.store.query("SELECT MAX(d0) FROM precursor_daily")
        if not d0 or not d0[0][0]:
            return
        import threading
        self._arch_thread = threading.Thread(target=self.archive_1m, args=(d0[0][0], trade_date.isoformat()),
                                             name="archive", daemon=True)
        self._arch_thread.start()

    def archive_1m(self, d0: str, d: str) -> int:
        from pathlib import Path
        from ..anatomy import fetch_day
        from ..research import ResearchDB
        store = Store(self.cfg.db_path)
        syms = sorted({r[0] for r in store.query("SELECT symbol FROM precursor_live WHERE d0=?", (d0,))}
                      | {r[0] for r in store.query("SELECT symbol FROM vsignals WHERE d0=?", (d0,))})
        rdb = ResearchDB(Path(self.cfg.db_path).parent / "research.db")
        n = 0
        for sym in syms:
            if rdb.q("SELECT 1 FROM bars_1m_done WHERE symbol=? AND d=?", (sym, f"full:{d}")):
                continue
            try:
                if fetch_day(self.c, rdb, sym, d0, d):
                    n += 1
            except Exception as e:
                log.debug("1분봉 저장 실패 %s: %s", sym, e)
        log.info("하루치 1분봉 저장 %s: %d/%d종목 (research.db)", d, n, len(syms))
        return n

    def ensure_rank_model(self, now: datetime) -> bool:
        """새 거래일 일봉이 들어왔거나 모델이 없으면 백그라운드로 다시 학습 (2~3분, 수집은 계속)."""
        from .. import rankmodel
        th = getattr(self, "_rank_thread", None)
        if th and th.is_alive():
            return False
        need_d = rankmodel.needs_train(self.cfg.db_path, now)
        need_n = rankmodel.needs_train(self.cfg.db_path, now, rankmodel.night_path(self.cfg.db_path))
        need_i = rankmodel.needs_train(self.cfg.db_path, now, rankmodel.intra_path(self.cfg.db_path))
        need_m = rankmodel.needs_train(self.cfg.db_path, now, rankmodel.dm_path(self.cfg.db_path))
        if not (need_d or need_n or need_i or need_m):
            return False
        import threading

        def job():
            for need, fn, nm in ((need_d, rankmodel.train, "일봉"), (need_n, rankmodel.train_night, "새벽"),
                               (need_i, rankmodel.train_intra, "장중"), (need_m, rankmodel.train_dm, "데이마켓")):
                if not need:
                    continue
                try:
                    fn(self.cfg.db_path, now)
                except Exception as e:
                    log.warning("%s 순위 모델 학습 실패: %s", nm, e)
        self._rank_thread = threading.Thread(target=job, name="rank_model", daemon=True)
        self._rank_thread.start()
        return True

    def ensure_precursor_daily(self, trade_date, session) -> None:
        """기준일 점수가 없으면 백그라운드로 전 종목 계산 (약 2,000번 일봉 조회 → 몇 분, 그동안 수집은 계속)."""
        exp = self._expected_d0(trade_date, session)
        if not exp or not self.universe or (self._pre_thread and self._pre_thread.is_alive()):
            return
        have = self.store.query("SELECT MAX(d0) FROM precursor_daily")
        if have and have[0][0] and have[0][0] >= exp.isoformat():
            return
        if self._pre_tried and self._pre_tried[0] == exp and self.clock() - self._pre_tried[1] < timedelta(minutes=30):
            return                                   # 방금 시도했는데 비었으면 30분 뒤 다시
        self._pre_tried = (exp, self.clock())
        import threading
        self._pre_thread = threading.Thread(target=self.build_precursor_daily, args=(exp, sorted(self.universe)),
                                            name="precursor", daemon=True)
        self._pre_thread.start()

    def build_precursor_daily(self, d0, symbols: list[str]) -> int:
        store = Store(self.cfg.db_path)                # 스레드 전용 연결
        rows, n = [], 0
        for sym in symbols:
            r = self._precursor_row(sym, d0, store)
            if r is False:
                continue
            if r and r["score"] >= 2:
                rows.append(r)
            n += 1
        store.put_precursor_daily(rows)
        log.info("급등 전조 일봉 점수 %s: %d종목 계산, 2점 이상 %d, %d점 이상 %d", d0, n, len(rows),
                 self.cfg.precursor_min_score, sum(1 for r in rows if r["score"] >= self.cfg.precursor_min_score))
        top = [r["symbol"] for r in sorted(rows, key=lambda r: -r["score"])][:200]
        self.build_stock_tags(d0, top, store)
        if self.notifier and self.cfg.precursor_daily_alert:
            try:
                from ..precursor import daily_list_text
                link = self.link() if self.link else None
                self.notifier.send(daily_list_text(self.cfg.db_path, self.cfg.precursor_daily_alert, link),
                                   buttons=[[{"text": "📊 전체 목록 보기", "url": f"{link}/#home"}]] if link else None)
            except Exception as e:
                log.warning("감시 목록 알림 실패: %s", e)
        return len(rows)

    def _precursor_row(self, sym: str, d0, store, src: str | None = None):
        """일봉 70개 → 전조 행 (기준일 봉이 없으면 None, 조회 실패면 False). 일봉은 daily_bars 에도 저장."""
        from ..precursor import daily
        d0s = d0 if isinstance(d0, str) else d0.isoformat()
        try:
            cs = (self.c.candles(sym, "1d", 70) or {}).get("candles", [])
        except Exception as e:
            log.debug("전조 일봉 실패 %s: %s", sym, e)
            return False
        bars = sorted((cd["timestamp"][:10], float(cd["openPrice"]), float(cd["highPrice"]), float(cd["lowPrice"]),
                       float(cd["closePrice"]), float(cd["volume"])) for cd in cs)
        bars = [b for b in bars if b[0] <= d0s]                    # 기준일 뒤(진행 중인 봉)는 뺀다
        store.put_daily_bars([{"symbol": sym, "d": b[0], "open": b[1], "high": b[2], "low": b[3], "close": b[4],
                               "volume": b[5]} for b in bars[-70:]])
        try:
            r = daily(bars)
        except (ValueError, ZeroDivisionError, statistics.StatisticsError) as e:
            log.debug("전조 일봉 계산 실패 %s: %s", sym, e)     # 데이터 불량(0 종가 등) 한 종목이 배치 전체를 죽이지 않게
            return False
        if not r or r["d0"] != d0s:
            return None
        if src:
            r["metrics"]["src"] = src
        return {"d0": r["d0"], "symbol": sym, "score": r["score"], "signals": json.dumps(r["signals"]),
                "metrics": json.dumps(r["metrics"]), "close": r["close"], "created": iso(self.clock())}

    def _rank_entrants(self, d0: str, have: set, daily_rows: dict) -> list[tuple]:
        """지금 랭킹(급락률 제외)에 든 유니버스 종목 중 목록 밖인 것 → 전조 행. 처음 보는 종목은 일봉으로 점수를 매겨 저장."""
        if self._rank_skip[0] != d0:
            self._rank_skip = (d0, set())
        skip = self._rank_skip[1]
        out, fetched = [], 0
        for (sym,) in self.store.query(
                "SELECT symbol FROM rankings WHERE ts=(SELECT MAX(ts) FROM rankings) AND type != 'TOP_LOSERS' "
                "GROUP BY symbol ORDER BY MIN(rank), symbol"):
            if len(out) >= self.cfg.precursor_rank_max:
                break
            if sym in have or sym in skip or sym not in self.universe:
                continue
            r = daily_rows.get(sym)
            if r is None:
                if fetched >= 10:                    # 한 번에 일봉 10개까지 (나머지는 다음 분에)
                    continue
                fetched += 1
                new = self._precursor_row(sym, d0, self.store, src="rank")
                if not new:
                    skip.add(sym)
                    continue
                self.store.put_precursor_daily([new])
                r = (sym, new["score"], new["signals"], new["metrics"], new["close"])
            out.append(r)
        return out

    @staticmethod
    def _worst_dilution(evs, today, price, fin, shares) -> float | None:
        """공시 속 증자 한도(진행 중 ATM·주식 매수 약정·최근 공모)를 지금 가격으로 환산한 추가 주식 + 워런트 → 발행주식 대비 %.
        단타맵 '최악이면 +2032%' 따라하기 (11/27). 금액은 공시 문구에서 읽은 가장 큰 달러 값이라 어림값이다."""
        if not price or not shares or price <= 0 or shares <= 0:
            return None
        usd = 0.0
        atm_at = None
        for e in sorted(evs, key=lambda e: e.filed):
            if e.kind == "ATM_NEW":
                atm_at = e
            elif e.kind == "ATM_TERMINATED":
                atm_at = None
        if atm_at and atm_at.amount:
            usd += atm_at.amount
        for e in evs:
            if e.kind == "EQUITY_LINE" and e.amount and (today - e.filed).days <= 540:
                usd += e.amount
        extra = usd / price + float((fin or {}).get("warrants") or 0)
        return extra / shares * 100 if extra else 0.0

    def build_stock_tags(self, d0, symbols: list[str], store=None) -> int:
        """ATM·워런트·공모·액면병합·상폐 통지·전환사채 태그 (SEC 공시 판정, 디스크 캐시라 두 번째부터 빠름)."""
        if not self.dilution:
            return 0
        from ..dilution import build_profile
        from ..motive import motives
        from ..screener import edgar as ed
        store = store or Store(self.cfg.db_path)
        try:
            tick = {str(r["ticker"]).upper(): int(r["cik"]) for r in self.dilution.edgar.ticker_map()}
        except Exception as e:
            log.warning("SEC 티커 목록 실패: %s", e)
            return 0
        today = datetime.fromisoformat(str(d0)).date() if not hasattr(d0, "year") else d0
        out = []
        for sym in symbols:
            cik = tick.get(sym)
            if not cik:
                continue
            try:
                evs = self.dilution.events(cik, today)
                fin = self.dilution.financials(cik, today)
                filings = ed.parse_submissions(self.dilution.submissions(cik, today))
            except Exception as e:
                log.debug("공시 태그 실패 %s: %s", sym, e)
                continue
            price = (self.universe.get(sym) or {}).get("last")
            prof = build_profile(evs, today, None, fin, price, None)
            ms = motives(evs, filings, fin, today, price)
            tags, info = [], {"dilution_score": prof.score}
            if prof.atm_active:
                tags.append("ATM 진행")
            if fin and fin.get("warrants") and fin.get("warrant_price"):
                tags.append(f"워런트 ${fin['warrant_price']:g}")
            recent = lambda kinds, days: next((e for e in sorted(evs, key=lambda e: e.filed, reverse=True)
                                               if e.kind in kinds and (today - e.filed).days <= days), None)
            off = recent({"PUBLIC_OFFERING", "REGISTERED_DIRECT", "TAKEDOWN", "PRIVATE_PLACEMENT", "SECURITIES_PURCHASE_AGREEMENT"}, 60)
            if off:
                tags.append(f"최근 공모 {off.filed:%m/%d}")
            elif any(m.key == "offering" for m in ms):
                tags.append("공모 대기")
            current = [e for e in evs if e.form.upper().startswith(("8-K", "6-K", "DEF 14", "PRE 14"))]
            recent_cur = lambda kinds, days: next((e for e in sorted(current, key=lambda e: e.filed, reverse=True)
                                                   if e.kind in kinds and (today - e.filed).days <= days), None)
            rs = recent_cur({"REVERSE_SPLIT"}, 365)       # 공모 설명서의 '과거 액면병합' 문구는 빼고
            if rs:
                tags.append(f"액면병합 {rs.filed:%y/%m/%d}")
                info["reverse_split"] = rs.filed.isoformat()
            if recent_cur({"CONVERTIBLE"}, 180):
                tags.append("전환사채")
            splits = {e.filed for e in current if e.kind == "REVERSE_SPLIT" and (today - e.filed).days <= 365}
            if len(splits) >= 2:
                tags.append(f"병합 상습 {len(splits)}회(1년)")
                info["reverse_split_n"] = len(splits)
            sh_row = store.query("SELECT shares FROM stock_info WHERE symbol=?", (sym,))
            worst = self._worst_dilution(evs, today, price, fin, sh_row[0][0] if sh_row and sh_row[0][0] else None)
            if worst is not None and worst >= 50:
                tags.append(f"희석 최악 발행주식의 +{worst:.0f}%")
            if worst is not None:
                info["worst_dilution_pct"] = round(worst)
            for m in ms:
                if m.key == "delisting":
                    tags.append(m.label)
                elif m.key == "cash" and m.label != "현금 바닥 추정":
                    tags.append(m.label)
            info["motives"] = [m.label for m in ms]
            out.append({"d0": str(d0), "symbol": sym, "tags": json.dumps(tags, ensure_ascii=False),
                        "info": json.dumps(info, ensure_ascii=False)})
        store.put_stock_tags(out)
        log.info("공시 태그 %s: %d종목", d0, len(out))
        return len(out)

    def poll_precursor_live(self, now: datetime, trade_date, session: str) -> None:
        """일봉 점수 높은 종목의 오늘 1분봉 → 거래 깨어남·슬금슬금 상승. 둘 다 켜지면 알림 (종목당 하루 한 번)."""
        from ..precursor import alert_grade, live, tier
        from ..vstrat import in_hours, signal_k
        from ..trading.strategies import SESSION_KO
        d0 = self.store.query("SELECT MAX(d0) FROM precursor_daily")
        if not d0 or not d0[0][0]:
            return
        d0 = d0[0][0]
        shares = dict(self.store.query("SELECT symbol, shares FROM stock_info WHERE shares > 0"))
        tiers = {}
        rows, all_rows = [], {}
        # 순위 모델(그날 고가 +30% 확률)이 있으면 확률 순으로 감시 — 2026 확인 기간, 상위 200 안에 그날 +30% 종목이
        # 든 비율 56% → 64%, +100% 종목 68% → 73% (예전: ★등급·점수 순). 모델이 없으면 예전 방식.
        from .. import rankmodel
        pr = rankmodel.probs(self.cfg.db_path, d0)
        if session in (PRE, REGULAR):                  # 03:45 뒤 새벽 모델, 04:00~15:30 ET 엔 5분마다 다시 매기는 장중 모델 순
            pr = rankmodel.live_probs(self.cfg.db_path, d0, str(trade_date), now) or pr
        for r in self.store.query("SELECT symbol, score, signals, metrics, close FROM precursor_daily WHERE d0=?", (d0,)):
            all_rows[r[0]] = r
            tiers[r[0]] = tier(json.loads(r[3] or "{}"), shares.get(r[0]), r[4])
            if (tiers[r[0]] or r[1] >= self.cfg.precursor_min_score or r[0] in pr) and json.loads(r[3] or "{}").get("src") != "rank":
                rows.append(r)
        rows.sort(key=lambda r: (-pr.get(r[0], -1.0), -tiers[r[0]], -r[1], -(json.loads(r[3] or "{}").get("vol_ratio") or 0)))
        rows = rows[:self.cfg.precursor_live_max]
        hot = set(self._fast_hot[1]) if self._fast_hot[0] == d0 else set()
        have = {x[0] for x in rows}
        for s in sorted(hot - have):                     # 빠른 훑기로 잡은 종목은 목록 밖이어도 1분 감시
            if s in all_rows:
                tiers.setdefault(s, tier(json.loads(all_rows[s][3] or "{}"), shares.get(s), all_rows[s][4]))
                rows.append(all_rows[s])
        keep = self._keep_watch(d0, trade_date, all_rows)   # 오르고 빠진 종목: 재가속할 수 있으니 계속 감시
        runners = self._runners(d0)
        self._rb_levels = {s: r["level"] for s, r in runners.items() if r["days"] >= 1}   # 실시간 재돌파 감시선
        if getattr(self, "_rb_d0", None) != d0:          # 새 거래일이면 '오늘 보냄' 표시 초기화
            self._rb_d0, self._rb_sent = d0, set()
        have = {x[0] for x in rows}
        # 며칠 전 급등주는 실시간 체결로 이미 보고 있으면 1분봉 조회는 건너뜀 (신호가 오면 그때 받는다) — 조회 수 절약
        rt_ok = bool(self._rt and self._rt.healthy)
        rt_only = {s for s in keep - have if rt_ok and s not in self._keep_today and s in self._rt_syms}
        for s in sorted(keep - have - rt_only):
            tiers.setdefault(s, tier(json.loads(all_rows[s][3] or "{}"), shares.get(s), all_rows[s][4]))
            rows.append(all_rows[s])
        ranked_in = set()                            # 목록 밖, 랭킹으로 들어온 종목 (전날 일봉에 티가 안 난 급등)
        if self.cfg.precursor_rank_max:
            for r in self._rank_entrants(d0, {x[0] for x in rows}, all_rows):
                tiers.setdefault(r[0], tier(json.loads(r[3] or "{}"), shares.get(r[0]), r[4]))
                ranked_in.add(r[0])
                rows.append(r)
        day_start = self.cal.bounds(trade_date, DAY)
        start = iso(day_start[0]) if day_start else iso(now - timedelta(hours=12))
        # 오늘(데이마켓 시작 뒤) 알림만 — 데이·프리·정규장의 d0 는 전 영업일이라 어제 애프터장 알림까지 같은 d0 로 잡혀
        # 오늘 하루 종일 그 종목 알림이 막혔다 (2026-11-05: 11/04 d0 알림 52건 중 28건이 전날 애프터장)
        prev_alert = dict(self.store.query("SELECT symbol, alerted FROM precursor_live WHERE d0=? AND alerted IS NOT NULL AND alerted>=?",
                                           (d0, start)))
        out = []
        skipped = 0
        for sym, score, sig, met, close in rows:
            cs = self._candles_if_traded(sym)
            if cs is None:
                continue
            if cs is self._SKIP:
                skipped += 1
                cs = self._cs_cache[sym][2]
            bars = sorted((iso(datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00"))), float(cd["openPrice"]),
                           float(cd["highPrice"]), float(cd["lowPrice"]), float(cd["closePrice"]), float(cd["volume"]))
                          for cd in cs)
            today = [b for b in bars if b[0] >= start]
            lv = live(today, close, now, shares.get(sym))
            lv["metrics"]["session"] = session
            # big300 비교(+20%대 그친 날 vs +300% 간 날): 정규장 열리기 전(프리·다크마켓)에 이미 +20% 찍은 종목이
            # 그날 +300% 까지 간 비율 17.3% (정규장에서 처음 +20% 찍은 종목은 2.6%) — 평소 대비 5.2배, 하루 한 번만 기록
            # 2026-11-05: 직전 10분 회전율 EARLY20_MIN_TURN10 %↑ 일 때만 (하루 17건 → 5.5건, 그 뒤 +30% 더 간 비율
            # 10~11월 16% → 27%, 6~9월 7% → 10%). 거래 없이 호가만 튄 +20% 를 거른다.
            sh_ = shares.get(sym)
            turn10 = sum(b[5] for b in today[-10:]) / sh_ * 100 if sh_ else None
            if session in (PRE, DAY) and (lv["metrics"].get("chg") or 0) >= 20 \
                    and turn10 is not None and turn10 >= EARLY20_MIN_TURN10 and not self.store.query(
                    "SELECT 1 FROM events WHERE symbol=? AND kind='early20' AND ts>=?", (sym, start)):
                if self.notifier and self._on("early20"):
                    from ..precursor import early20_text
                    self._gsend(sym, lv["metrics"].get("price"), early20_text(sym, (self.universe.get(sym) or {}).get("name"),
                                                     lv["metrics"]["chg"], lv["metrics"].get("price"),
                                                     SESSION_KO.get(session, session), turn10)
                                       + self._chase_line(self.store, sym, lv["metrics"].get("price")))
                self._event(now, sym, "early20", f"🌙 {sym} 정규장 전 +20% 돌파 ({SESSION_KO.get(session, session)})",
                           lv["metrics"]["chg"])
            if session in (PRE, REGULAR) and self._on("breakout"):
                from ..precursor import breakout_signal
                bo = breakout_signal(today, close, sh_)
                if bo:
                    from ..precursor import breakout_text
                    if self.notifier:
                        self._gsend(sym, bo["price"], breakout_text(sym, (self.universe.get(sym) or {}).get("name"),
                                                     bo["price"], bo["chg"], bo["dv5"], bo["r15"], bo["mcap"],
                                                     SESSION_KO.get(session, session)))
                    self._event(now, sym, "breakout",
                               f"🚀 {sym} 고점 돌파(외부 신호 재현, 시총 ${bo['mcap']/1e6:.0f}M, {SESSION_KO.get(session, session)})",
                               bo["chg"])
                    try:
                        self._b1_order(now, sym, bo["price"])
                    except Exception as e:                  # 가상 전략 실패가 알림·피드를 막지 않게
                        log.debug("B1 주문 실패 %s: %s", sym, e)
            if session in (PRE, REGULAR):
                self._early_watch(now, session, sym, score, today, shares.get(sym), start)
            # 알림 = 1분 거래(회전율 0.5%+ 또는 $5만+, +5%↑)가 처음 터진 그 분 (최근 3분 안 — 재시작 직후 지난 신호로 몰려 오지 않게).
            # 정규장에 처음 터진 건 거의 안 이어져서(10/23 정규장 알림 65건 중 의미 있게 움직인 것 2건) 알림 없이 기록만.
            k = signal_k(today, close, shares.get(sym))
            burst = k is not None and k >= len(today) - 3
            if burst:
                lv["signals"].append("burst")
                lv["metrics"]["grade"], lv["metrics"]["grade_why"] = alert_grade(
                    today[k][0], tiers[sym], close, json.loads(met or "{}").get("vol_ratio"))
            fire = (burst and sym not in prev_alert and not self._alerted(self.store, d0, sym, start)
                    and not self._rt_covers(sym))   # 실시간 체결로 보는 종목만 실시간 쪽이 맡는다
            # (11/07: 예전엔 웹소켓이 살아 있으면 무조건 넘겼는데 웹소켓은 70종목뿐이라, 칸 밖 종목은 신호가 떠도 알림이
            #  아무 데서도 안 나갔음 — SGRX +178%·XELB·OFAL·SMTK·HAO·AMOD 등 거래 몰린 놓침 31건 중 다수)
            out.append({"d0": d0, "symbol": sym, "ts": iso(now), "signals": json.dumps(lv["signals"]),
                        "metrics": json.dumps(lv["metrics"]), "alerted": iso(now) if fire else prev_alert.get(sym)})
            if fire:
                self._alert(self.store, now, session, sym, score, sig, met, lv, tiers[sym],
                            (["랭킹 진입"] if sym in ranked_in else []) + (["빠른 포착"] if sym in hot else []))
            elif (sym in keep or sym in prev_alert) and not self._rt_covers(sym):
                self._reaccel_check(self.store, now, session, d0, sym, today, close, shares.get(sym), start)
            if sym in self._rb_levels and len(today) > 2 and not self._rt_covers(sym):
                self._approach_bars(now, session, sym, today, close)
                self._bottom_bounce_check(self.store, now, session, sym, today[-1][4], close)
            if self.cfg.vsignal and session != AFTER:      # 가상 매매는 알림과 따로: 1분 거래 터짐 → 아래 지정가
                self._vtrade(now, d0, sym, score, close, today, shares.get(sym), session, start)
        if skipped:
            log.debug("1분 감시 %d종목 중 %d종목은 체결 없어 1분봉 안 받음", len(rows), skipped)
        # 구독 우선: 오늘 알림·+30% → 감시 상위 → 며칠 전 급등주 (최근 것부터)
        old = sorted((s for s in keep if s in runners and s not in self._keep_today), key=lambda s: runners[s]["days"])
        first = [x[0] for x in rows if x[0] in keep and x[0] not in old]
        self._rt_set(first + [x[0] for x in rows if x[0] not in keep] + old)
        for r in out:                                    # 루프 도는 사이 실시간 쪽이 보낸 알림 표시를 덮어쓰지 않게
            if not r["alerted"]:
                r["alerted"] = self._alerted(self.store, d0, r["symbol"])
        self.store.put_precursor_live(out)

    @staticmethod
    def _alerted(store, d0: str, sym: str, since: str | None = None):
        """since(그날 데이마켓 시작) 뒤에 나간 알림 시각. since 를 안 주면 d0 전체."""
        r = store.query("SELECT alerted FROM precursor_live WHERE d0=? AND symbol=? AND alerted IS NOT NULL", (d0, sym))
        if not r or (since and r[0][0] < since):
            return None
        return r[0][0]

    def _keep_watch(self, d0: str, trade_date, all_rows: dict) -> set:
        """오르고 빠졌다고 감시에서 빼지 않는다: 오늘 알림 나간 종목 · 오늘 전일 대비 +30% 찍은 종목 ·
        최근 3거래일 안에 고가 +50% 찍은 종목 (2일차·3일차 재가속). 일봉 점수(all_rows)가 있는 것만."""
        out = {s for (s,) in self.store.query("SELECT symbol FROM precursor_live WHERE d0=? AND alerted IS NOT NULL", (d0,))}
        if self._fast_hot[0] == d0:
            out |= set(self._fast_hot[1])
        td = trade_date.isoformat() if trade_date else None
        if td:
            for s, mx in self.store.query("SELECT symbol, high FROM day_high WHERE trade_date=?", (td,)):
                r = all_rows.get(s)
                if r and r[4] and mx and mx >= r[4] * 1.3:
                    out.add(s)
        self._keep_today = {s for s in out if s in all_rows}
        out |= set(self._runners(d0))                    # 며칠 전 급등주 (63% 가 30거래일 안에 또 +30% 급등, 절반 넘게 4일 이후)
        return {s for s in out if s in all_rows}

    def _runners(self, d0: str) -> dict:
        """최근 keep_days 거래일 안에 고가 +keep_min_run% 찍은 종목 → {급등일, 급등폭, 며칠 전, 그 뒤 최고(=재돌파선), 그 뒤 최저}. 기준일마다 한 번."""
        c = getattr(self, "_runner_cache", None)
        if c and c[0] == d0:
            return c[1]
        ds = [d for (d,) in self.store.query("SELECT DISTINCT d FROM daily_bars WHERE d<=? ORDER BY d DESC LIMIT ?", (d0, self.cfg.keep_days))]
        out: dict = {}
        if ds:
            idx = {d: i for i, d in enumerate(ds)}
            k = 1 + self.cfg.keep_min_run / 100
            for s, d, chg in self.store.query(
                    """SELECT b.symbol, b.d, (b.high / p.close - 1) * 100 FROM daily_bars b JOIN daily_bars p ON p.symbol=b.symbol
                         AND p.d=(SELECT MAX(d) FROM daily_bars WHERE symbol=b.symbol AND d<b.d)
                       WHERE b.d>=? AND b.d<=? AND p.close>0 AND b.high>=p.close*? ORDER BY b.d""", (ds[-1], d0, k)):
                out[s] = {"run_d": d, "run_chg": chg, "days": idx[d] + 1}      # 가장 최근 급등일 (d0 = 장중 기준 전 거래일 → 1일 전)
            for s, r in out.items():
                hl = self.store.query("SELECT MAX(high), MIN(low) FROM daily_bars WHERE symbol=? AND d>=? AND d<=?", (s, r["run_d"], d0))
                after = self.store.query("SELECT MIN(low) FROM daily_bars WHERE symbol=? AND d>? AND d<=?", (s, r["run_d"], d0))
                r["level"], r["low"] = hl[0][0], (after[0][0] if after and after[0][0] else hl[0][1])
        self._runner_cache = (d0, out)
        return out

    def _approach(self, store, now, session, sym: str, price: float, stage: int, dollar: float | None, pc: float | None) -> bool:
        """며칠 전 급등주가 그 뒤 최고가에 다가옴 → 1단계 '👀 접근'(15% 아래) · 2단계 '🎯 임박'(5% 아래). 단계마다 하루 한 번, 넘기 전에만."""
        from ..precursor import APPROACH, alert_buttons, approach_text
        from ..trading.strategies import SESSION_KO
        r = (getattr(self, "_runner_cache", None) or (None, {}))[1].get(sym)
        if not r or not r["days"] or price > r["level"] * 1.02:
            return False                                 # 이미 넘은 뒤면 늦음
        title = APPROACH[stage - 1][3]
        trade_date, _ = self.cal.classify(now)
        b = self.cal.bounds(trade_date, DAY) if trade_date else None
        start = iso(b[0]) if b else iso(now - timedelta(hours=12))
        if store.query("SELECT 1 FROM events WHERE symbol=? AND kind='approach' AND ts>=? AND text LIKE ?", (sym, start, title[:2] + "%")):
            return False
        if pc is None:
            row = store.query("SELECT close FROM daily_bars WHERE symbol=? ORDER BY d DESC LIMIT 1", (sym,))
            pc = row[0][0] if row else None
        self._ev_last.pop((sym, "approach"), None)       # 1단계 직후 2단계도 남게 (10분 제한 무시)
        self._event(now, sym, "approach", f"{title[:2]} {sym} {title[2:].strip()} (고점 ${r['level']:.4g}까지 {(r['level'] / price - 1) * 100:+.1f}%"
                    f" · {r['days']}일 전 +{r['run_chg']:.0f}%)", (price / pc - 1) * 100 if pc else None, store=store)
        log.info("고점 %s %s $%.4g → $%.4g (%d일 전 급등)", title, sym, price, r["level"], r["days"])
        self._fast_hot[1].add(sym)
        if self.notifier and self._on("approach"):
            link = None
            try:
                link = self.link() if self.link else None
            except Exception:
                pass
            oh = self._overhead(store, sym, price)
            self._gsend(sym, price, approach_text(sym, (self.universe.get(sym) or {}).get("name"), r, stage, price, pc,
                                             SESSION_KO.get(session, session), dollar, [oh] if oh else None),
                               buttons=alert_buttons(sym, link))
        return True

    def _bottom_bounce_check(self, store, now, session, sym: str, price: float, pc: float | None) -> bool:
        """며칠 전 급등주가 그 뒤 깊게 빠졌다가(일봉 기준) 바닥 찍고 다시 오르기 시작 — 2차 파동 초입.
        고점 접근(approach)은 옛 고점 가까이 와야 뜨고, 재가속(reaccel)은 당일 눌림만 보니 그 사이는 못 잡았었다.
        하루 한 번, 아직 고점 접근 단계(80% 아래)로 넘어가기 전에만."""
        from ..precursor import BOTTOM_BOUNCE_PCT, alert_buttons, bottom_bounce_text
        from ..trading.strategies import SESSION_KO
        r = (getattr(self, "_runner_cache", None) or (None, {}))[1].get(sym)
        if not r or not r["days"] or not r["low"] or price >= r["level"] * 0.80:
            return False                                  # 이미 고점 접근 단계면 approach 가 맡는다
        if (price / r["low"] - 1) * 100 < BOTTOM_BOUNCE_PCT:
            return False
        since = iso(now - timedelta(hours=18))
        if store.query("SELECT 1 FROM events WHERE symbol=? AND kind='bottom_bounce' AND ts>=?", (sym, since)):
            return False
        self._event(now, sym, "bottom_bounce",
                    f"🌊 {sym} 바닥 ${r['low']:.4g} 찍고 재반등 (지금 ${price:.4g} · 옛 고점 ${r['level']:.4g}까지 {(r['level'] / price - 1) * 100:+.0f}%"
                    f" · {r['days']}일 전 +{r['run_chg']:.0f}%)", (price / pc - 1) * 100 if pc else None, store=store)
        log.info("바닥 재반등 %s $%.4g → $%.4g (%d일 전 급등)", sym, r["low"], price, r["days"])
        self._fast_hot[1].add(sym)
        if self.notifier and self._on("bottom_bounce"):
            link = None
            try:
                link = self.link() if self.link else None
            except Exception:
                pass
            self._gsend(sym, price, bottom_bounce_text(sym, (self.universe.get(sym) or {}).get("name"), price, r["low"],
                                                   r["level"], r["days"], r["run_chg"], SESSION_KO.get(session, session)),
                               buttons=alert_buttons(sym, link))
        return True

    def _approach_bars(self, now, session, sym: str, today: list, pc) -> None:
        """웹소켓이 없을 때 1분봉으로: 최근 2분에 선을 처음 넘어왔으면 (그 전엔 종가가 선 아래)."""
        from ..precursor import APPROACH
        lvl = self._rb_levels[sym]
        before, last2 = today[:-2], today[-2:]
        hi2 = max(b[2] for b in last2)
        for stage, k, need_x, _, _ in reversed(APPROACH):
            line = lvl * k
            if (sym, stage) in self._rb_sent or hi2 < line or (before and max(b[4] for b in before) >= line):
                continue
            base = sum(b[5] for b in before[-30:]) / max(1, len(before[-30:]))
            if need_x and last2[-1][5] < need_x * max(base, 1.0):
                continue
            if self._approach(self.store, now, session, sym, last2[-1][4], stage, sum(b[4] * b[5] for b in last2), pc):
                self._rb_sent.update({(sym, s_) for s_ in range(1, stage + 1)})
            break

    def _reaccel_check(self, store, now, session, d0, sym, today, pc, shares, start) -> bool:
        """급등 뒤 15% 눌렸다 10% 다시 오르고 최근 2분 거래가 붙으면 '🔁 재가속' (한 파동에 한 번, 20분 간격, 하루 5번까지).
        big300 비교(+20%대 그친 날 vs +300% 간 날): 그날 재가속이 거듭될수록 +300% 비율이 뚜렷이 올라가
        (1번째 18%·2번째 30%·3번째 44%·4번째 64%·5번째 77%, 기준 3.3%) 뒤쪽일수록 더 의미 있는 신호라 3번에서 끊지 않는다."""
        from ..precursor import REACCEL_DEEP_BOUNCE, REACCEL_DEEP_DROP, REACCEL_REPEAT_MIN_GAIN, reaccel, reaccel_text
        from ..trading.strategies import SESSION_KO
        if len(today) < 5:
            return False
        evs = [r[0] for r in store.query("SELECT ts FROM events WHERE symbol=? AND kind='reaccel' AND ts>=? ORDER BY ts", (sym, start))]
        if len(evs) >= 5 or (evs and now - datetime.fromisoformat(evs[-1]) < timedelta(minutes=20)):
            return False
        alerted = self._alerted(store, d0, sym, start)
        since = max([x for x in (start, alerted, evs[-1] if evs else None) if x])  # 직전 알림 뒤의 고점부터 다시 센다
        r = reaccel(today, since) or reaccel(today, since, drop=REACCEL_DEEP_DROP, bounce=REACCEL_DEEP_BOUNCE)
        if not r:
            return False
        lp = getattr(self, "_reaccel_px", None)
        if lp is None:
            lp = self._reaccel_px = {}
        last_px = lp.get((d0, sym))
        if last_px and r["price"] < last_px * (1 + REACCEL_REPEAT_MIN_GAIN / 100):
            return False                                 # 같은 종목 재알림은 직전 재가속 알림가보다 3%↑일 때만 (반복 알림 합치기)
        r["deep"] = r["drop"] <= -REACCEL_DEEP_DROP          # 깊게 눌렸다 반등 5% 만에 일찍 뜬 것 (또는 보통 조건이 깊은 눌림)
        last2 = today[-2:]
        d2, v2 = sum(b[4] * b[5] for b in last2), sum(b[5] for b in last2)
        if not (d2 >= 5e4 or (shares and v2 / shares * 100 >= 0.5)):
            return False                                 # 반등에 거래가 안 붙으면 아직
        n = len(evs) + 1
        self._event(now, sym, "reaccel", f"🔁 {sym} 재가속 {n}번째 (고점 ${r['high']:.4g} → {r['drop']:+.0f}% → 반등 {r['bounce']:+.0f}%"
                    f" · 2분 ${d2 / 1e3:.0f}K)", (r["price"] / pc - 1) * 100 if pc else None, store=store)
        lp[(d0, sym)] = r["price"]
        log.info("재가속 %s %d번째 (눌림 %.0f%% → 반등 %.0f%%)", sym, n, r["drop"], r["bounce"])
        self._fast_hot[1].add(sym)
        if self.notifier and self._on("reaccel"):
            from ..precursor import alert_buttons
            link = None
            try:
                link = self.link() if self.link else None
            except Exception:
                pass
            oh = self._overhead(store, sym, r["price"])
            self._gsend(sym, r["price"], reaccel_text(sym, self._stock_name(sym, store), r, pc, SESSION_KO.get(session, session), n,
                                            d2, [oh] if oh else None) + self._chase_line(store, sym, r["price"]),
                               buttons=alert_buttons(sym, link))
        return True

    def _overhead(self, store, sym: str, price) -> str | None:
        """'매물대 두꺼움 35% · 저항 $2.09 (+3%)' — +10% 돌파 뒤 +30% 연장률: 두꺼움 7% vs 그 외 11% (일봉 8.5천 건)."""
        from .. import overhead
        try:
            return overhead.label(overhead.for_symbol(self._mq(store), sym, price))
        except Exception as e:
            log.debug("매물대 실패 %s: %s", sym, e)
            return None

    def _perf_note(self, kind: str) -> str:
        """알림 근거 옆 숫자: 끝난 거래일 실제 결과가 20건 넘게 쌓이면 그걸, 아니면 연구 결과."""
        import time
        from .. import alertperf
        c = getattr(self, "_perf_cache", None)
        if not c or time.time() - c[0] > 3600:
            try:
                c = self._perf_cache = (time.time(), alertperf.stats(self._mq(), self._rq()))
            except Exception as e:
                log.debug("알림 성과 실패: %s", e)
                c = self._perf_cache = (time.time(), {})
        s = c[1].get(kind) or {}
        if s.get("n", 0) >= 20:
            return f" (과거 {s['n']}건 적중률 {s['win'] / s['n'] * 100:.0f}% · 당일 +30% {s['hit30'] / s['n'] * 100:.0f}%)"
        return " (연구: +30% 선도달 약 50%)"

    CHASE_RUN_PCT = 10.0     # 30분 저점 대비 이만큼 이미 오른 뒤 알림 = 추격 (11/07: 이 구간 알림 −5% 먼저 61%, +10% 먼저 17%)

    def _run_up(self, store, sym, price) -> tuple[float | None, int]:
        """최근 30분 1분봉 저점 대비 지금 몇 % 올랐나 · 저점 뒤 양봉 수."""
        try:
            since = iso(datetime.now(timezone.utc) - timedelta(minutes=30))
            b = store.query("SELECT open, low, close FROM bars_1m WHERE symbol=? AND ts>=? ORDER BY ts", (sym, since))
        except Exception:
            return None, 0
        if len(b) < 3:
            return None, 0
        lo = min(x[1] for x in b if x[1]) if any(x[1] for x in b) else None
        px = price or b[-1][2]
        if not lo or not px:
            return None, 0
        li = max(i for i, x in enumerate(b) if x[1] == lo)
        return (px / lo - 1) * 100, sum(1 for x in b[li:] if x[2] and x[0] and x[2] > x[0])

    def _from_high(self, store, sym, price, now=None) -> str | None:
        """'고점 $1.10 뒤 64분 −19%': 최근 3시간 1분봉 고점에서 지금까지 얼마나 빠졌나 (5% 이상, 고점 2분 뒤부터).
        단타맵 따라하기(11/27): 알림에 '오른 폭'만 있고 '고점 뒤 빠진 폭'이 없어 늦은 알림을 못 알아봤다."""
        try:
            now = now or datetime.now(timezone.utc)
            b = store.query("SELECT ts, high, close FROM bars_1m WHERE symbol=? AND ts>=? ORDER BY ts",
                            (sym, iso(now - timedelta(hours=3))))
        except Exception:
            return None
        b = [x for x in b if x[1]]
        if len(b) < 3:
            return None
        hi = max(x[1] for x in b)
        hts = max(x[0] for x in b if x[1] == hi)
        px = price or b[-1][2]
        if not px or not hi:
            return None
        mins = (now - datetime.fromisoformat(hts)).total_seconds() / 60
        drop = (px / hi - 1) * 100
        if drop > -5 or mins < 2:
            return None
        return f"고점 ${hi:.4g} 뒤 {mins:.0f}분 {drop:.0f}%"

    def _chase_line(self, store, sym, price) -> str:
        run, greens = self._run_up(store, sym, price)
        if run is None or run < self.CHASE_RUN_PCT:
            return ""
        return (f"\n⚠️ 이미 30분 저점 대비 +{run:.0f}% (양봉 {greens}개) — 늦은 알림·추격 주의: "
                f"이 구간 알림은 과거 61% 가 −5% 먼저 (+10% 먼저 17%). 눌림 기다리기")

    def _alert(self, store, now, session, sym, score, sig, met, lv, tier_, extra_tags) -> None:
        """거래 터짐 한 건: 급등 전조 조건(presurge)이면 '🚨 급등 전조' 전체, 아니면 '📶 거래 터짐' 짧은 신호 (세션 상관없이)."""
        from ..precursor import (MIN_BURST_TURN3, TIER_LABEL, alert_buttons, alert_grade, alert_text, ask_depth, momo_flags,
                                 presurge, runner_tag, signal_text)
        r = (getattr(self, "_runner_cache", None) or (None, {}))[1].get(sym)
        if r and r["days"]:                              # 며칠 전 급등주면 알림에 표시
            extra_tags = [runner_tag(r)] + list(extra_tags)
        m = lv["metrics"]
        fh = self._from_high(store, sym, m.get("price"), now)
        if fh:
            extra_tags = [fh] + list(extra_tags)
        dm = json.loads(met or "{}")
        _sh = store.query("SELECT shares FROM stock_info WHERE symbol=?", (sym,))
        _shares = (_sh[0][0] if _sh and _sh[0][0] else None) or self._rt_shares.get(sym)
        turn3 = (m.get("vol_3m") or 0) / _shares * 100 if _shares else None
        m["turn3"] = turn3
        m["grade"], m["grade_note"] = alert_grade(iso(now), tier_, None, dm.get("vol_ratio"), turn3, _shares, m.get("dollar_3m"),
                                                  momo_flags(m, session))
        m["presurge"], why = presurge(iso(now), tier_, m.get("price") and m["price"] / (1 + (m.get("chg") or 0) / 100),
                                      dm.get("vol_ratio"), m.get("chg"), session, turn3)
        if not m["presurge"]:        # 조건(전날 대비 +5%↑ & $5 미만·전날 거래량 50배+·★★★ 중 하나)을 못 채우면 '급등 전조'가 아니라 거래 터짐
            late = (self._run_up(store, sym, m.get("price"))[0] or 0) >= self.CHASE_RUN_PCT
            if late:                 # 이미 많이 오른 뒤의 '거래 터짐'은 보내지 않고 기록만 (설거지 방지, 11/07)
                log.info("거래 터짐 %s: 이미 30분 저점 대비 +%.0f%% 라 알림 생략", sym, self._run_up(store, sym, m.get("price"))[0])
            if self.notifier and self._on("burst") and (turn3 or 0) >= MIN_BURST_TURN3 and not late:   # 회전율 낮은 터짐은 기록만 (알림 과다, 11/02)
                link = None
                try:
                    link = self.link() if self.link else None
                except Exception:
                    pass
                from ..trading.strategies import SESSION_KO
                oh = self._overhead(store, sym, m.get("price"))
                self._gsend(sym, m.get("price"), signal_text(sym, (self.universe.get(sym) or {}).get("name"), lv, SESSION_KO.get(session, session),
                                               extra_tags + ([TIER_LABEL[tier_]] if tier_ else []) + ([oh] if oh else [])),
                                   buttons=alert_buttons(sym, link))
            log.info("거래 터짐 신호 %s (%s)", sym, session)
            self._event(now, sym, "burst", f"📶 {sym} 거래 터짐 ({m.get('chg', 0):+.1f}% · 3분 ${m.get('dollar_3m', 0) / 1e3:.0f}K · "
                        f"{session} · 회전 {m['turn3'] if m.get('turn3') is not None else 0:.2f}% · {m.get('grade', '-')}등급)",
                        m.get("chg"), store=store)
            return
        m["grade_why"] = why
        from ..trading.strategies import SESSION_KO
        try:
            lv["metrics"]["ask10"] = ask_depth(self.c.orderbook(sym), lv["metrics"].get("price"))
        except Exception as e:
            log.debug("호가 실패 %s: %s", sym, e)
        m = lv["metrics"]
        if self.notifier:
            day = {"score": score, "signals": json.loads(sig or "[]"), "metrics": json.loads(met or "{}")}
            link = None
            try:
                link = self.link() if self.link else None
            except Exception:
                pass
            sh = store.query("SELECT shares FROM stock_info WHERE symbol=?", (sym,))
            tg = store.query("SELECT tags FROM stock_tags WHERE symbol=? ORDER BY d0 DESC LIMIT 1", (sym,))
            pats = [lab for k, lab in (("compress", "응축"), ("accum", "매집 의심"), ("base", "바닥 다지기")) if k in day["signals"]]
            self.notifier.send(alert_text(sym, (self.universe.get(sym) or {}).get("name"), day, lv,
                                          SESSION_KO.get(session, session), link, now,
                                          shares=sh[0][0] if sh and sh[0][0] else None,
                                          tags=["근거: " + " · ".join(m["grade_why"]) + self._perf_note("precursor")]
                                          + ([oh] if (oh := self._overhead(store, sym, m.get("price"))) else [])
                                          + ([TIER_LABEL[tier_]] if tier_ else []) + extra_tags
                                          + (["호가 얇음"] if (m.get("ask10") or 9e18) < (m.get("dollar_3m") or 0) else [])
                                          + (json.loads(tg[0][0]) if tg else []) + pats)
                               + self._chase_line(store, sym, m.get("price")),
                               buttons=alert_buttons(sym, link))
        log.info("급등 전조 알림 %s (%s)", sym, " · ".join(m["grade_why"]))
        self._event(now, sym, "precursor", f"🚨 {sym} 급등 전조 ({' · '.join(m['grade_why'])} · "
                    f"{m.get('chg', 0):+.1f}% · 3분 ${m.get('dollar_3m', 0) / 1e3:.0f}K · {session} · {m.get('grade', '-')}등급)",
                    m.get("chg"), store=store)

    # ---------- 실시간: 웹소켓 체결 → 최근 60초 거래대금·회전율·평소 대비 거래량 → 바로 알림 (등락률은 안 봄) ----------
    def _sweep_min_dollar(self, now: datetime | None = None) -> float:
        """지금 세션의 '구독 뒤 2분 안 웹소켓 대금' 기준 ($). 설정을 못 읽으면 RT_TRIAL_MIN_DOLLAR."""
        t = (now or datetime.now(timezone.utc)).astimezone(ET)
        h = t.hour + t.minute / 60
        ses = DAY if h >= 20 or h < 4 else PRE if h < 9.5 else REGULAR if h < 16 else AFTER
        try:
            return float(self._settings.get()["sweep_min_dollar"][ses])
        except Exception:
            return float(getattr(self, "RT_TRIAL_MIN_DOLLAR", 5e3))

    def _rt_set(self, symbols) -> None:
        """구독할 종목 (1분 감시 목록 + 랭킹 훑기로 새로 잡은 종목). 새 종목은 1분봉으로 평소 거래량을 채운다."""
        hot = self._fast_hot[1] if self._fast_hot[0] else set()
        # 순서: 지금(30분 안) 순위에 보인 활발한 종목, 최근 본 순 → 🧬 급등 이력 감시(상위 dna_rt_max) → 나머지 감시 목록 + 예전 활발 종목.
        # (11/07: 하루 동안 순위에 든 종목이 87~123개라 70칸을 넘는데 순서 없는 set 이라 방금 뜬 종목이 잘릴 수 있었음)
        seen = getattr(self, "_fast_seen", None) or {}
        cut = time.time() - 1800
        # 지금 실시간 체결이 붙는 종목(최근 5분 웹소켓 대금 $2만↑, 큰 순)은 계속 앞에, 식은 종목은 뒤로 → 칸 밖이면 1분 조회(REST)로
        m = int(time.time() // 60)
        act = {s: sum(v for k, v in d.items() if k >= m - 4) for s, d in list(self._rt_dmin.items())}
        # 11/09: 잡힌 지 2분 넘었는데 웹소켓 대금이 기준도 안 붙은 종목은 '최근'에서 빼서 칸을 비운다 (다시 움직이면 다시 앞으로)
        # 11/12: 기준은 세션별 (데이마켓은 거래가 정규장의 수십 분의 1 — 설정 탭 sweep_min_dollar)
        trial = time.time() - getattr(self, "RT_TRIAL_SEC", 120)
        min_d = self._sweep_min_dollar()
        recent = sorted((s for s in hot if seen.get(s, 0) >= cut and (seen.get(s, 0) >= trial or act.get(s, 0) >= min_d)),
                        key=lambda s: -seen.get(s, 0))
        rset = set(recent)
        stale = [s for s in hot if s not in rset]
        active = sorted((s for s, v in act.items() if v >= 2e4), key=lambda s: -act[s])
        quiet = {s for s in self._rt_syms if act.get(s, 0) < 2e4}
        dna = self._dna[1][:getattr(self.cfg, "dna_rt_max", 20)]
        rest = [s for s in list(symbols) if s not in quiet] + [s for s in list(symbols) if s in quiet]
        probe = list(getattr(self, "_sweep_probe", None) or {})   # 훑기로 막 잡혀 거래대금 확인 중 (맨 앞, 2분까지)
        tvhot = list(getattr(self, "_tv_hot", None) or [])          # 트레이딩뷰: 지금 5분 거래대금 큰 순 (10초마다 바뀜)
        ncand = list(getattr(self, "_ncands", None) or [])[:self.NCAND_RT_MAX]   # 오늘 급등 후보 (전날 밤 점수 5점↑)
        want = list(dict.fromkeys(probe + tvhot + recent + active + ncand + dna + rest + stale))
        if self._rt:
            if hasattr(self._rt, "track"):                # LS: 유니버스 전체는 콜백 없이 가격·분봉·순위 캐시용으로 구독
                self._rt.track(list(want))                # 11/18: 유니버스 2,600 전부 구독하던 것 중단 — 순위(g3112·트레이딩뷰)가 후보를 올리고 구독은 그 후보만
            want = want[:self._rt.max_symbols]
            self._rt.pin(want)
            self._rt.pin_books(want)                     # 앞쪽(랭킹 훑기로 잡은 활발한 종목 먼저) book_max 개만 호가도
        for s in want:
            if s not in self._rt_seeded:
                self._rt_seeded.add(s)
                self._rt_q.put(("seed", s))
        self._rt_syms = set(want)

    def _table_ok(self, name: str) -> bool:
        return bool(self.store.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))

    def refresh_miss(self) -> int:
        """📝 놓친 급등주 복기: 일봉 마지막 날(d)의 애프터장까지 끝난 뒤 하루 한 번 → miss_review 에 쌓고 텔레그램 정리."""
        from .. import miss
        d = (self.store.query("SELECT MAX(d) FROM daily_bars") or [[None]])[0][0]
        if not d or d == getattr(self, "_miss_d", None):
            return 0
        now_et = self.clock().astimezone(ET)
        if now_et.date().isoformat() == d and now_et.hour < 20:
            return 0                                     # 그날 애프터장(20시 ET)이 끝나야 1분봉이 다 모임
        self._miss_d = d
        done = self._table_ok("miss_review") and self.store.query("SELECT 1 FROM miss_review WHERE d=? LIMIT 1", (d,))
        d, rows = miss.review(self.store.db, d)
        if not rows:
            return 0
        miss.save(self.store.db, d, rows)
        if not done and self.notifier and self._on("miss"):
            self.notifier.send(miss.summary_text(d, rows, miss.history(self.store.db)))
        log.info("📝 놓친 급등주 복기 %s: %d종목 (놓침 %d)", d, len(rows), sum(1 for r in rows if r["verdict"] == "miss"))
        return len(rows)

    def refresh_dna(self) -> list[str]:
        """🧬 급등 이력 감시 목록: 일봉 마지막 날이 바뀌면 다시 뽑아 dna_watch 에 저장하고 실시간 구독 앞쪽에 넣는다."""
        from .. import dna
        d0 = (self.store.query("SELECT MAX(d) FROM daily_bars") or [[None]])[0][0]
        if not d0 or d0 == self._dna[0]:
            return []
        d0, rows = dna.compute(self.store.db, d0)
        prev = dna.previous(self.store.db, d0)
        new_list = not self.store.query("SELECT 1 FROM dna_watch WHERE d0=? LIMIT 1", (d0,)) if self._table_ok("dna_watch") else True
        dna.save(self.store.db, d0, rows)
        self._dna = (d0, [r["symbol"] for r in rows])
        # 장 끝나고 일봉이 새로 들어와 목록이 처음 바뀐 때 한 번 텔레그램 정리 (수집기 재시작 때는 같은 날 다시 안 보냄)
        if new_list and self.notifier and self._on("dna"):
            names = {s: (self.universe.get(s) or {}).get("name") for s in self._dna[1]}
            self.notifier.send(dna.summary_text(d0, rows, prev, names, self.store.db))
        if self._rt:
            self._rt_set(list(self._rt_syms))
        log.info("🧬 급등 이력 감시 %d종목 (%s 일봉): %s", len(rows), d0, ", ".join(self._dna[1][:15]))
        return self._dna[1]

    def _on_book(self, sym: str, bids: list, asks: list, t: float | None = None) -> None:
        """두 번째 웹소켓(호가) 스레드에서 호가마다: 매수 1호가 추적(물량 흡수) + 5단계까지 기록(종목당 1초에 1번)."""
        t = t if t is not None else time.time()
        if bids:
            self._absorb.book(sym, t, bids[0][0], bids[0][1])
        self._ticks.add_book(t, sym, json.dumps(bids[:5]), json.dumps(asks[:5]))

    def _absorb_alert(self, store, sym: str, ev: dict) -> bool:
        """🧲 물량 흡수 알림 (실시간 스레드). 발행주식 대비 너무 작은 흡수(0.05% 미만)는 기록만."""
        from ..absorb import absorb_text
        from ..trading.strategies import SESSION_KO
        now = self.clock()
        _, session = self.cal.classify(now)
        if session not in (DAY, PRE, REGULAR, AFTER):
            return False
        sh = self._rt_shares.get(sym)
        turn = ev["hit_vol"] / sh * 100 if sh else None
        if turn is not None and turn < 0.05:
            return False
        name = (self.universe.get(sym) or {}).get("name")
        last = (self._rt_px.get(sym) or (None, None))[1]
        self._event(now, sym, "absorb", f"🧲 {sym} 물량 흡수 ${ev['price']:g} 매도 ${ev['dollar'] / 1e3:.0f}K 받아 줌 "
                    f"(보이던 잔량 {ev['x']:.0f}배)", ev["dollar"], store=store)
        if self.notifier and self._on("absorb"):
            self._gsend(sym, last, absorb_text(sym, name, ev, last, SESSION_KO.get(session, session), turn)
                               + self._chase_line(store, sym, last))
        log.info("물량 흡수 %s $%g 매도 $%.0f (잔량 %.1f배, %.0f초)", sym, ev["price"], ev["dollar"], ev["x"], ev["held"])
        return True

    def _on_trade(self, sym: str, price: float, vol: float, t: float | None = None) -> None:
        """웹소켓 스레드에서 체결마다. 무거운 일(1분봉 조회·알림·정리)은 큐로 넘긴다."""
        from collections import deque
        t = t if t is not None else time.time()
        tk = getattr(self, "_rt_tick_t", None)
        if tk is None:
            tk = self._rt_tick_t = {}
        tk[sym] = int(t)                                 # 웹소켓 마지막 체결 (초) → 1분봉 다시 받을지 판단
        self._ticks.add_trade(t, sym, price, vol)
        ev = self._absorb.trade(sym, t, price, vol)
        if ev:
            self._ticks.add_absorb(t, sym, ev)
            if t - self._ab_fired.get(sym, 0.0) >= 1800:
                self._ab_fired[sym] = t
                self._rt_q.put(("absorb", sym, ev))
        for o in self._vorders.get(sym, ()):            # 걸려 있는 가상 지정가: 체결가가 지정가 이하로 찍히면 바로 체결
            if not o.get("_filling") and o["entry"] and price <= o["entry"]:
                o["_filling"] = True
                self._rt_q.put(("vfill", o["id"], price))
        for v in self._vopen.get(sym, ()):              # 보유 중 가상 포지션: 체결가로 바로 판단
            hi = max(self._vhi.get(v["id"], 0.0), v["high"] or 0.0, price)
            self._vhi[v["id"]] = hi
            if not v.get("_closing") and self._vexit(v, price, hi, self.clock()) not in (None, "애프터장 마감 정리"):
                v["_closing"] = True
                self._rt_q.put(("vclose", v["id"], price))
        self._rt_px[sym] = (datetime.fromtimestamp(t, timezone.utc).isoformat(), price)
        acc = self._rt_acc.setdefault(sym, [0.0, 0.0])
        acc[0] += vol
        acc[1] += price * vol
        w = self._rt_win.setdefault(sym, deque())
        w.append((t, price, vol))
        while w and t - w[0][0] > 180:
            w.popleft()
        mins = self._rt_min.setdefault(sym, {})
        m = int(t // 60)
        mins[m] = mins.get(m, 0.0) + vol
        dmin = self._rt_dmin.setdefault(sym, {})
        dmin[m] = dmin.get(m, 0.0) + price * vol
        if len(dmin) > 12:
            for k in sorted(dmin)[:-10]:
                dmin.pop(k, None)
        if len(mins) > 45:
            for k in sorted(mins)[:-40]:
                mins.pop(k, None)
        lvl = self._rb_levels.get(sym)
        if lvl:                                          # 며칠 전 급등주: 그 뒤 최고가의 15%·5% 아래 선을 넘어오는 순간
            from ..precursor import APPROACH
            prev, self._rt_last[sym] = self._rt_last.get(sym), price
            if prev is not None and price <= lvl * 1.02:
                d60, v60 = sum(p * v for _, p, v in w), sum(v for _, _, v in w)
                base = sum(v for k, v in mins.items() if m - 31 <= k <= m - 2) / 30
                for stage, k, need_x, _, _ in reversed(APPROACH):
                    line = lvl * k
                    if not (prev < line <= price) or (sym, stage) in self._rb_sent:
                        continue
                    if d60 < (1e4 if stage == 2 else 2e4) or (need_x and v60 < need_x * max(base, 1.0) * 1.0):
                        continue                         # 거래가 안 붙은 선 넘기는 아직
                    self._rb_sent.update({(sym, s_) for s_ in range(1, stage + 1)})   # 2단계면 1단계도 건너뜀
                    self._rt_q.put(("approach", sym, price, stage, d60))
                    break
        self._fast_check(sym, t, price, w, mins, m)
        ls = getattr(self, "_last_session", None)
        if ls and ls[1] in (PRE, REGULAR) and self._slow_cross(ls[0], sym, price, w[0][1]):
            self._rt_q.put(("slow", sym, price, ls[0], ls[1]))
        if t - self._rt_fired.get(sym, 0) < getattr(self.cfg, "rt_cooldown_seconds", 600) \
                or not self._settings.get().get("realtime", True):
            return
        d60 = sum(p * v for _, p, v in w)
        v60 = sum(v for _, _, v in w)
        sh = self._rt_shares.get(sym)
        try:
            sess = self.cal.classify(self.clock())[1]
        except Exception:
            sess = "REGULAR"
        min_d = (getattr(self.cfg, "rt_min_dollar_by_session", None) or {}).get(sess, self.cfg.rt_min_dollar)
        if not (d60 >= min_d or (sh and d60 >= self.cfg.rt_min_turn_dollar
                                 and self.cfg.rt_min_turnover <= v60 / sh * 100 <= 1000)):
            return
        base = sum(v for k, v in mins.items() if m - 31 <= k <= m - 2) / 30   # 직전 30분 분당 평균 (지금 분·직전 분 제외)
        surge = (getattr(self.cfg, "rt_surge_by_session", None) or {}).get(sess, self.cfg.rt_surge)
        if sym in self._rt_seeded:
            if v60 < surge * max(base, 1.0):
                return
        elif d60 < min_d * 3:
            return
        d3 = sum(v for k, v in dmin.items() if m - 2 <= k <= m)
        if d3 < getattr(self.cfg, "rt_min_dollar_3m", 0):
            return
        kind = "burst"
        first = self._rt_wave.get(sym)
        if first and t - first[0] >= getattr(self.cfg, "second_wave_min_minutes", 5) * 60:
            move = (price / first[1] - 1) * 100 if first[1] else 0
            if -getattr(self.cfg, "second_wave_max_drop_pct", 8.0) <= move <= 2.0:
                kind = "flow2"
                self._rt_wave.pop(sym, None)
            else:
                self._rt_wave[sym] = (t, price)
        elif not first:
            self._rt_wave[sym] = (t, price)
        self._rt_fired[sym] = t
        self._rt_q.put(("alert", sym, d60, v60, price, kind))

    # ⚡ 빠른 알림 (2026-11-07): 첫 거래량 터지는 1분 안에 바로. 1분봉 10/15~11/06 검증에서 나머지 조합은 다 손해였고
    # '발행주식 2천만↓ + 60초 대금 $5만↑ + 정규장 + 아직 30분 저점 대비 +8% 미만'만 앞뒤 기간 둘 다 본전 이상
    # (+10% 먼저 15% · −5% 먼저 22% · 30분 뒤 중앙 +0.2%). 매수 신호 아님 — 남보다 빨리 보는 용도.
    FAST_MAX_SHARES = 2e7
    FAST_MIN_DOLLAR = 5e4
    FAST_MIN_UP = 2.0          # 60초 안 상승 %
    FAST_MIN_VX = 5.0          # 60초 거래량 ÷ 직전 30분 분당 평균
    FAST_MAX_RUN = 8.0         # 30분 저점 대비 이미 이만큼 오르면 '빠른' 아님

    def _fast_check(self, sym, t, price, w, mins, m) -> None:
        sh = self._rt_shares.get(sym)
        if not sh or sh > self.FAST_MAX_SHARES or not w or sym not in self._rt_seeded:
            return
        sent = getattr(self, "_fast_sent", None)
        if sent is None:
            sent = self._fast_sent = {}
        day = datetime.fromtimestamp(t, timezone.utc).date()
        if sent.get(sym) == day:
            return
        d60 = sum(p * v for _, p, v in w)
        if d60 < self.FAST_MIN_DOLLAR:
            return
        p0 = w[0][1]
        up = (price / p0 - 1) * 100 if p0 else 0
        if up < self.FAST_MIN_UP:
            return
        base = sum(v for k, v in mins.items() if m - 31 <= k <= m - 2) / 30
        vx = sum(v for _, _, v in w) / max(base, 1.0)
        if vx < self.FAST_MIN_VX:
            return
        try:
            if self.cal.classify(self.clock())[1] != REGULAR:
                return
        except Exception:
            return
        sent[sym] = day
        self._rt_q.put(("fast", sym, price, d60, up, vx))

    def _fast_alert(self, store, sym, price, d60, up, vx) -> bool:
        run, greens = self._run_up(store, sym, price)
        if run is not None and run >= self.FAST_MAX_RUN:
            log.info("빠른 알림 %s 생략: 이미 30분 저점 대비 +%.0f%%", sym, run)
            return False
        now = self.clock()
        sh = self._rt_shares.get(sym)
        name = (self.universe.get(sym) or {}).get("name") or ""
        turn = d60 / price / sh * 100 if sh and price else None
        self._event(now, sym, "fast", f"⚡ {sym} 빠른 알림 60초 +{up:.1f}% ${d60 / 1e3:.0f}K 거래량 {vx:.0f}배", up, store=store)
        if self.notifier and self._on("fast"):
            lines = [f"⚡ 빠른 알림 · {sym}" + (f"({name})" if name else ""),
                     f"💵 ${price:.4g} · 60초 +{up:.1f}% · 60초 대금 ${d60 / 1e3:.0f}K · 거래량 평소 {vx:.0f}배"
                     + (f" · 회전율 {turn:.2f}%" if turn is not None else ""),
                     f"30분 저점 대비 +{run:.0f}% — 아직 초입" if run is not None else "막 터짐 — 아직 초입",
                     "검증: 이런 순간 +10% 먼저 15% · −5% 먼저 22% (본전 수준). 남보다 빨리 보는 용도, 매수 신호 아님"]
            self._gsend(sym, price, "\n".join(lines))
        log.info("빠른 알림 %s 60초 +%.1f%% $%.0f 거래량 %.0f배", sym, up, d60, vx)
        return True

    def _rt_worker(self) -> None:
        import queue
        store = Store(self.cfg.db_path)                  # 스레드 전용 연결
        self._rt_shares = dict(store.query("SELECT symbol, shares FROM stock_info WHERE shares > 0"))
        try:        # 재시작 전 프로세스가 남긴 60초 값은 이어서 줄어들 창이 없어 영원히 맨 위에 박힌다 → 시작할 때 비움
            with store.db:
                store.db.execute("UPDATE live_tick SET vol_60s=0, amt_60s=0, vol_180s=0, amt_180s=0 "
                                 "WHERE vol_60s>0 OR amt_60s>0 OR vol_180s>0 OR amt_180s>0")
        except Exception:
            pass
        last_refresh = 0.0
        while True:
            if (self._rt_px or self._rt_win) and time.time() - self._rt_flush >= 1:
                try:
                    acc, self._rt_acc = self._rt_acc, {}
                    window_now = time.time()
                    w60 = win60(self._rt_win, window_now)
                    w180 = win180(self._rt_win, window_now)
                    px = list(self._rt_px.items())
                    store.put_live_ticks([{"symbol": k, "ts": v[0], "last": v[1],
                                           "vol_3s": acc.get(k, (0.0, 0.0))[0], "amt_3s": acc.get(k, (0.0, 0.0))[1],
                                           "vol_60s": w60.get(k, (0.0, 0.0))[0], "amt_60s": w60.get(k, (0.0, 0.0))[1]}
                                          | {"vol_180s": w180.get(k, (0.0, 0.0))[0],
                                             "amt_180s": w180.get(k, (0.0, 0.0))[1]}
                                          for k, v in px])
                    # 3초 동안 체결이 없던 종목도 60초 값은 줄어들어야 한다 (오래된 체결이 창 밖으로 빠짐)
                    seen = {k for k, _ in px}
                    with store.db:
                        store.db.executemany("UPDATE live_tick SET vol_60s=?, amt_60s=?, vol_180s=?, amt_180s=? WHERE symbol=?",
                                             [(*w60.get(k, (0.0, 0.0)), *w180[k], k)
                                              for k in w180 if k not in seen])
                    for k, samples in list(self._rt_win.items()):
                        while samples and window_now - samples[0][0] > 180:
                            samples.popleft()
                        if not samples:
                            self._rt_win.pop(k, None)
                except Exception:
                    pass
                self._rt_px.clear()
                self._rt_flush = time.time()
            if time.time() - self._ticks_flush >= 3:     # 체결·호가·흡수 기록 → state/ticks.db
                self._ticks_flush = time.time()
                try:
                    self._ticks.flush()
                except Exception as e:
                    log.warning("ticks.db 기록 실패: %s", str(e)[:120])
            if time.time() - last_refresh >= 5:          # 보유 중 가상 포지션 목록 (실시간 정리용) + 그 종목 구독
                self._vopen_refresh(store)
                last_refresh = time.time()
            try:
                job = self._rt_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if job[0] == "seed":
                    self._rt_seed(job[1])
                elif job[0] == "vclose":
                    self._rt_vclose(store, job[1], job[2])
                elif job[0] == "vfill":
                    self._rt_vfill(store, job[1], job[2])
                elif job[0] == "approach":
                    now = self.clock()
                    _, session = self.cal.classify(now)
                    self._approach(store, now, session, job[1], job[2], job[3], job[4], None)
                elif job[0] == "absorb":
                    self._absorb_alert(store, job[1], job[2])
                elif job[0] == "fast":
                    self._fast_alert(store, *job[1:])
                elif job[0] == "slow":
                    self._slow_confirm(self.clock(), job[3], job[4], job[1], job[2], store)
                else:
                    self._rt_alert(store, *job[1:])
            except Exception as e:
                log.warning("실시간 처리 실패 %s: %s", job[:2], str(e)[:160])
                if not getattr(self, "_rt_tb_seen", None):
                    self._rt_tb_seen = set()
                if (job[0], str(e)[:60]) not in self._rt_tb_seen:       # 같은 오류의 상세 위치는 처음 한 번만 남긴다 (원인 추적용)
                    self._rt_tb_seen.add((job[0], str(e)[:60]))
                    log.exception("실시간 처리 실패 상세 %s", job[:2])

    def _vopen_refresh(self, store) -> None:
        by: dict = {}
        orders: dict = {}
        source_symbols: set[str] = set()
        for r in store.query("SELECT * FROM vsignals WHERE status IN ('OPEN','ORDER')"):
            v = self._vrow(r)
            if self._paper_alert_limit_active(v):
                source_symbols.add(v["symbol"])
                continue
            (by if v["status"] == "OPEN" else orders).setdefault(v["symbol"], []).append(v)
        self._vopen, self._vorders = by, orders
        new = (set(by) | set(orders) | source_symbols) - self._rt_syms
        if new:
            self._rt_set(list(new) + list(self._rt_syms))

    def _rt_vfill(self, store, vid: int, price: float) -> None:
        """실시간 체결가가 가상 지정가에 닿음 → 지정가로 체결 (실제 주문이면 줄 선 순서에 따라 안 될 수도 있다)."""
        r = store.query("SELECT * FROM vsignals WHERE id=? AND status='ORDER'", (vid,))
        if not r:
            return
        v = self._vrow(r[0])
        if self._paper_alert_limit_active(v):
            return
        now = self.clock()
        _, session = self.cal.classify(now)
        lim = v["entry"]
        with store.db:
            cur = store.db.execute("UPDATE vsignals SET status='OPEN', opened=?, entry=?, high=?, low=?, last=? WHERE id=? AND status='ORDER'",
                                   (iso(now), lim, lim, min(lim, price), price, vid))
        if cur.rowcount:
            self._vnotify("buy", vid, session, store)
            self._vopen_refresh(store)

    def _rt_vclose(self, store, vid: int, price: float) -> None:
        r = store.query("SELECT * FROM vsignals WHERE id=? AND status='OPEN'", (vid,))
        if not r:
            return
        if self._paper_alert_limit_active(self._vrow(r[0])):
            return
        now = self.clock()
        _, session = self.cal.classify(now)
        self._vupdate(store, self._vrow(r[0]), price, now, session, hi=self._vhi.get(vid))

    def _rt_seed(self, sym: str) -> None:
        """구독 시작할 때 최근 40분 1분봉으로 평소 거래량을 채워 둔다 (재시작 직후 몰림 방지)."""
        try:
            cs = (self.c.candles(sym, "1m", 40) or {}).get("candles", [])
        except Exception as e:
            log.debug("실시간 평소 거래량 실패 %s: %s", sym, e)
            return
        mins = self._rt_min.setdefault(sym, {})
        for cd in cs:
            end = datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00")).timestamp()
            k = int((end - 30) // 60)
            mins[k] = max(mins.get(k, 0.0), float(cd["volume"]))

    def _early_watch(self, now, session, sym, score, today, shares, start, store=None) -> bool:
        """👀 초기 경보 (알림만, 매수 없음): 10분 +3%·1분 회전율 0.05%·양봉이 그날 처음 나온 직후(최근 3분)인데
        프리장이면서 전날 일봉 점수 9↑ 이거나, 1시간 안에 공시·뉴스가 있던 종목. 하루 한 번."""
        from ..precursor import EARLY_MIN_SCORE, early_watch, early_watch_text
        from ..trading.strategies import SESSION_KO
        store = store or self.store
        hit = early_watch(today, shares)
        if not hit or hit[0] < len(today) - 3:
            return False
        if store.query("SELECT 1 FROM events WHERE symbol=? AND kind='early_watch' AND ts>=?", (sym, start)):
            return False
        cut = iso(now - timedelta(minutes=60))
        info = store.query("SELECT form FROM filings WHERE symbol=? AND accepted>=? ORDER BY accepted DESC LIMIT 1", (sym, cut))
        why = f"1시간 안 공시 {info[0][0]}" if info else None
        if not why and store.query("SELECT 1 FROM news WHERE symbol=? AND published>=? LIMIT 1", (sym, cut)):
            why = "1시간 안 보도자료"
        if not why and session == PRE and (score or 0) >= EARLY_MIN_SCORE:
            why = f"전날 일봉 점수 {score}"
        if not why:
            return False
        _, up, turn = hit
        price = today[-1][4]
        name = (self.universe.get(sym) or {}).get("name")
        self._event(now, sym, "early_watch", f"👀 {sym} 초기 경보 10분 +{up:.1f}% ({why})", up, store=store)
        if self.notifier and self._on("early_watch"):
            self._gsend(sym, price, early_watch_text(sym, name, up, turn, price, SESSION_KO.get(session, session), why)
                               + self._chase_line(store, sym, price))
        log.info("초기 경보 %s 10분 +%.1f%% 회전율 %.2f%% (%s)", sym, up, turn, why)
        return True

    def _rt_alert(self, store, sym: str, d60: float, v60: float, price: float, kind: str = "burst") -> None:
        from ..trading.messages import money_s
        now = self.clock()
        trade_date, session = self.cal.classify(now)
        if session not in (DAY, PRE, REGULAR, AFTER):
            return
        d0 = store.query("SELECT MAX(d0) FROM precursor_daily")
        if not d0 or not d0[0][0]:
            return
        d0 = d0[0][0]
        pc = store.query("SELECT close FROM daily_bars WHERE symbol=? AND d=?", (sym, d0))
        pc = pc[0][0] if pc and pc[0][0] else price
        sh = self._rt_shares.get(sym)
        turn = v60 / sh * 100 if sh else None
        # 발행주식 많은 종목은 1분 회전율이 1% 미만으로 자주 나와서, 소수점 1자리면 '0.0%'(진짜 0처럼 보임)가 돼
        # 버린다 → 1% 미만일 때는 2자리로.
        tag = f"⚡ 실시간 1분 {money_s(d60)}" + (f" · 회전율 {turn:.2f}%" if turn is not None and turn < 1 else
                                                f" · 회전율 {turn:.1f}%" if turn is not None else "")
        log.info("실시간 거래 터짐 %s 60초 $%.0f 회전율 %s", sym, d60, f"{turn:.2f}%" if turn is not None else "-")
        if kind == "flow2":
            tag = f"🔁 2차 거래대금 재유입 · {tag}"
            self._event(now, sym, "flow2", f"🔁 {sym} 2차 거래대금 재유입 (앞선 파동 뒤 다시 붙음)", d60, store=store)   # store 필수: 이 스레드 전용 연결
        self._fast_confirm(now, trade_date, session, store, d0, sym, pc, check=False, tags=[tag])

    def _watch_now(self, symbols, store=None) -> None:
        """종목을 지금 바로 실시간 구독·1분 감시·가상 매매 대상에 넣는다 (일봉 점수가 없으면 계산)."""
        store = store or self.store
        d0 = store.query("SELECT MAX(d0) FROM precursor_daily")
        if not d0 or not d0[0][0]:
            return
        d0 = d0[0][0]
        if self._fast_hot[0] != d0:
            self._fast_hot = (d0, set())
        self._fast_hot[1].update(symbols)
        for s in symbols:
            self._promote(s, datetime.now(timezone.utc))
            if not store.query("SELECT 1 FROM precursor_daily WHERE d0=? AND symbol=?", (d0, s)):
                row = self._precursor_row(s, d0, store, src="fast")
                if row:
                    store.put_precursor_daily([row])
        self._rt_set(list(self._rt_syms))

    def _day_dollar(self, sym: str) -> float:
        """오늘 데이마켓 누적 거래대금 (1분봉 합). precursor_live 에 없는 종목용 폴백."""
        try:
            cs = (self.c.candles(sym, "1m", 500) or {}).get("candles", [])
            return sum(float(cd["volume"]) * float(cd["closePrice"]) for cd in cs)
        except Exception as e:
            log.debug("거래대금 조회 실패 %s: %s", sym, e)
            return 0.0

    def pre_open_watch(self, now: datetime, trade_date) -> list[str]:
        """동부 03:55 (데이마켓 끝나기 직전) 한 번: 데이마켓에서 거래가 터졌거나 +15% 넘게 오른 종목 → '프리 개장 주목' 알림.
        10/23 LABT 는 데이마켓 23:03 에 +20% 였다가 04:01 프리 개장 1분 만에 +122% — 개장 순간에 끝나는 경우가 있다.
        순위는 등락률이 아니라 거래대금(실제 수급이 붙었는지) 기준 — 등락률만 보면 거래 거의 없이 호가만 튄 종목이
        위로 올라오는 문제가 있었다."""
        from ..trading.messages import money_s, pct, px
        t = now.astimezone(ET)
        if not (t.hour == 3 and t.minute >= 55) or getattr(self, "_pre_open_sent", None) == trade_date:
            return []
        self._pre_open_sent = trade_date
        d0 = self.store.query("SELECT MAX(d0) FROM precursor_daily")
        if not d0 or not d0[0][0]:
            return []
        d0 = d0[0][0]
        day_start = self.cal.bounds(trade_date, DAY)
        start = iso(day_start[0]) if day_start else iso(now - timedelta(hours=8))
        burst = {r[0] for r in self.store.query("SELECT symbol FROM precursor_live WHERE d0=? AND alerted>=?", (d0, start))}
        live_dollar = {}
        for s, m in self.store.query("SELECT symbol, metrics FROM precursor_live WHERE d0=?", (d0,)):
            try:
                live_dollar[s] = json.loads(m or "{}").get("dollar_today")
            except Exception:
                pass
        pcs = dict(self.store.query("SELECT symbol, close FROM daily_bars WHERE d=?", (d0,)))
        cands = []
        for s, v in self.universe.items():
            pc, last = pcs.get(s), v.get("last")
            if pc and last and (s in burst or last >= pc * 1.15):
                cands.append((s, v.get("name") or "", last, (last / pc - 1) * 100, s in burst))
        rows = [(s, n, p, c, b, live_dollar.get(s) if live_dollar.get(s) is not None else self._day_dollar(s))
               for s, n, p, c, b in cands]
        rows.sort(key=lambda r: -r[5])
        rows = rows[:15]
        if not rows:
            return []
        self._watch_now([r[0] for r in rows])
        if self.notifier and self._on("pre_open"):
            self.notifier.send("\n".join(["🌅 프리마켓 개장(04:00 ET) 주목 — 데이마켓에서 움직인 종목 (거래대금 순)", "──────────────"]
                                         + [f"{s} {n} · {px(p)} ({pct(c)}) · {money_s(d)}" + (" · 거래 터짐" if b else "")
                                           for s, n, p, c, b, d in rows]
                                         + ["", "개장 순간 한 번에 터지는 경우가 있어 실시간 구독에 고정했습니다"]))
        log.info("프리 개장 주목 %d종목: %s", len(rows), ", ".join(r[0] for r in rows))
        return [r[0] for r in rows]

    def day_open_watch(self, now: datetime, trade_date) -> list[str]:
        """🌙 데이마켓 개장(20:00 ET) 30분 뒤 한 번: 장 마감 뒤 뉴스로 개장부터 +10% 넘게 갭 상승하고 거래가 붙은 종목 목록.
        놓친 급등주 복기(11/07): 놓친 것의 16% 가 데이마켓 개장 직후 갭으로 시작. 하지만 이 종목들을 그 자리에서 사면
        −10% 먼저 85% (+20% 먼저 13%) — 그날 +30% 는 44% 가 찍지만 갭에서 이미 다 오른 것. 그래서 '추격 금지 · 눌림·재가속 지켜보기' 목록."""
        from ..trading.messages import money_s, pct, px
        t = now.astimezone(ET)
        if not (t.hour == 20 and t.minute >= 30) or getattr(self, "_day_open_sent", None) == trade_date:
            return []
        self._day_open_sent = trade_date
        d0 = (self.store.query("SELECT MAX(d) FROM daily_bars") or [[None]])[0][0]
        pcs = dict(self.store.query("SELECT symbol, close FROM daily_bars WHERE d=? AND close>0", (d0,)))
        cands = [(s, v.get("name") or "", v["last"], (v["last"] / pcs[s] - 1) * 100) for s, v in self.universe.items()
                 if pcs.get(s) and v.get("last") and v["last"] >= pcs[s] * 1.10]
        cands.sort(key=lambda r: -r[3])
        rows = []
        b = self.cal.bounds(trade_date, DAY)
        start = b[0] if b else now - timedelta(minutes=30)
        for s, n, p, c in cands[:40]:
            try:                                         # 데이 개장 뒤 거래대금만
                cs = (self.c.candles(s, "1m", 60) or {}).get("candles", [])
                d = sum(float(cd["volume"]) * float(cd["closePrice"]) for cd in cs
                        if datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00")) > start)
            except Exception:
                continue
            if d >= 5e4:
                rows.append((s, n, p, c, d))
        rows.sort(key=lambda r: -r[4])
        rows = rows[:15]
        if not rows:
            return []
        self._watch_now([r[0] for r in rows])
        for s, n, p, c, d in rows:
            self._event(now, s, "day_gap", f"🌙 {s} 데이마켓 개장 갭 {c:+.0f}% ({money_s(d)})", c)
        if self.notifier and self._on("day_open"):
            self.notifier.send("\n".join(["🌙 데이마켓 개장 갭 상승 — 장 마감 뒤 뉴스로 +10%↑ 시작, 거래 붙음 (거래대금 순)", "──────────────"]
                                         + [f"{s} {n} · {px(p)} ({pct(c)}) · {money_s(d)}" for s, n, p, c, d in rows]
                                         + ["", "⚠️ 추격 금지 — 이 자리에서 사면 −10% 먼저 85% (11/07 검증). 그날 +30% 는 44% 가 찍음:",
                                            "실시간 구독에 넣었으니 눌렸다 다시 붙는 재가속 알림을 기다리세요"]))
        log.info("데이 개장 갭 %d종목: %s", len(rows), ", ".join(r[0] for r in rows))
        return [r[0] for r in rows]

    # ---------- 랭킹 훑기: 거래대금·거래량 실시간 랭킹에 새로 든 종목을 바로 실시간 구독 ----------
    def _fast_loop(self) -> None:
        store = Store(self.cfg.db_path)                  # 스레드 전용 연결
        while True:
            t0 = time.time()
            try:
                now = self.clock()
                trade_date, session = self.cal.classify(now)
                if session in (DAY, PRE, REGULAR) and self.universe:
                    self.fast_scan(now, trade_date, session, store)
            except Exception as e:
                log.warning("랭킹 훑기 실패: %s", str(e)[:160])
            try:
                if session in (DAY, PRE, REGULAR, AFTER) and self.cfg.vsignal \
                        and ("A1" in self.cfg.vsignal_strategies or "B1" in self.cfg.vsignal_strategies):
                    self._a1_tick(now, session, store)
            except Exception as e:
                log.warning("A1/B1 관리 실패: %s", str(e)[:160])
            time.sleep(max(1.0, self.cfg.fast_scan_seconds - (time.time() - t0)))

    # 전 종목 현재가 따로 훑기 (2026-11-09): 메인 루프의 가격 폴링은 다른 일과 같이 돌아 실제 20~60초 간격이었음.
    # 이 스레드는 현재가만 3초마다 받아(약 2,900종목 = 15번 묶음 조회) 움직이기 시작한 종목을 바로 웹소켓 구독에 올린다.
    # 구독(70칸)에 들어가면 그 뒤로는 체결마다 실시간 판단(급등·점화·천천히 오름·가상 매매).
    SWEEP_UP = 3.0          # 약 1분 전보다 +3% (막 움직이기 시작)
    SWEEP_MIN_PX = 0.05
    # +3% 가 처음 보인 뒤 SWEEP_HOLD_SEC 동안 그 가격 −2% 안에서 버텨야 구독 (11/12: 9/8~11/11 1분봉, 걸린 뒤 5분 안 −5%↓
    # '바로 죽음'이 22~30%. 1분 버팀 조건이 그걸 54~63% 거르고 진짜(+20% 더 감)는 70~82% 남김 → 늦음을 줄이려 30초로)
    SWEEP_HOLD_SEC = 30
    TV_RT_SLOTS = 40        # 실시간 구독 70칸 중 트레이딩뷰 '돈 붙은 종목' 몫
    LOWPRI_DAY_UP = 10.0    # 뒷순위 종목은 전날 대비 이만큼 올라야 훑기에서 잡음
    SWEEP_HOLD_KEEP = 0.98
    SWEEP_CONFIRM_SEC = 60  # 버팀 확인을 기다리는 최대 시간 (훑기가 밀려도 이 안에 다시 보이면 판단)
    RT_TRIAL_SEC = 120      # 구독에 올린 뒤 이 시간 안에 웹소켓 대금이 세션별 기준(설정 sweep_min_dollar)도 안 붙으면 뒤로 (칸 비우기)
    RT_TRIAL_MIN_DOLLAR = 5e3   # 설정을 못 읽을 때 기본값

    def _gsend(self, sym: str, price, text: str, **kw) -> bool:
        """알림 보내기 전에 등급·당일 파동·과거 확률을 붙이고, ⚠(★ 조건 없음 + 아직 +10% 미만, 과거 결국 +20% 6%)는 안 보낸다.
        스레드마다 읽기 전용 연결을 잠깐 연다 (알림 때만)."""
        from .. import alertgrade
        from .store import ro_uri
        cache = getattr(self, "_grade_cache", None)
        if cache is None or len(cache) > 5000:
            cache = self._grade_cache = {}
        try:
            g = alertgrade.for_symbol(ro_uri(self.cfg.db_path), sym, float(price) if price else 0.0, self.clock(), cache)
        except Exception as e:
            log.debug("등급 실패 %s: %s", sym, e)
            g = {"skip": False, "line": ""}
        if g.get("skip"):
            log.info("알림 생략 (⚠ 등급: ★ 조건 없음 · 아직 +%.0f%%) %s · %s", g.get("chg") or 0, sym, text.split("\n", 1)[0][:60])
            return False
        self.notifier.send(text + g.get("line", ""), **kw)
        return True

    def _tv_dollar(self, sym: str, max_age: float = 30.0) -> float:
        """트레이딩뷰 마지막 조회의 지금 1분봉 거래대금 ($). 조회가 max_age 초보다 오래됐거나 없으면 0."""
        tv = getattr(self, "_tv", None)
        if not tv or time.time() - tv[0] > max_age:
            return 0.0
        d = tv[1].get(sym)
        return float(d["d1"]) if d else 0.0

    def _trig_feed(self, snap: dict, now: datetime, session: str, store) -> None:
        """트리거 순간 호가 로거에 스냅샷을 넘긴다 (collector/triggerlog.py). 예외는 전부 삼킨다 — 연구용 기록이 수집기를 멈추면 안 됨."""
        if not getattr(self.cfg, "trigger_log", False):
            return
        try:
            if self._trig is None:
                from .triggerlog import TriggerQuoteLogger
                self._trig = TriggerQuoteLogger(self.c, self.cfg.db_path, max_per_min=self.cfg.trigger_quote_max_per_min,
                                                start_delay_s=self.cfg.trigger_start_delay_s, fresh_s=self.cfg.trigger_fresh_s)
                self._trig.start()
                log.info("트리거 순간 호가 로거 시작 (분당 %d회 이하, 기록 전용)", self.cfg.trigger_quote_max_per_min)
            td, _ = self.cal.classify(now)
            self._trig.feed(snap, now.timestamp(), session, td.isoformat() if td else None, store)
        except Exception as e:
            if time.time() - self._trig_warn > 300:
                self._trig_warn = time.time()
                log.warning("트리거 호가 로거 오류(무시, 감시·알림은 계속): %s", e)

    def _tv_status(self) -> dict:
        tv = getattr(self, "_tv", None)
        tvs = getattr(self, "_tvs", None)
        return {"on": bool(tvs), "age_sec": round(time.time() - tv[0], 1) if tv else None, "symbols": len(tv[1]) if tv else 0,
                "realtime": getattr(tvs, "realtime", None), "hot": len(getattr(self, "_tv_hot", None) or []),
                "error": getattr(self, "_tv_err", "")}

    def _tv_loop(self) -> None:
        """10초마다 트레이딩뷰 전 종목 → 1분봉 거래대금이 세션 기준을 넘고 움직이는 종목을 5분 거래대금 순으로 줄 세워
        실시간 구독 70칸 맨 앞에 (돈 빠진 종목은 밀려남). 새로 든 종목은 훑기 '잡힘'과 똑같이 올린다."""
        from .. import tvscan
        store = Store(self.cfg.db_path)                  # 스레드 전용 연결
        fails, pause_until = 0, 0.0
        while True:
            t0 = time.time()
            if t0 < pause_until:
                time.sleep(min(30.0, pause_until - t0))
                continue
            try:
                now = self.clock()
                _, session = self.cal.classify(now)
                if session in (DAY, PRE, REGULAR, AFTER) and self.universe:
                    snap = self._tvs.snapshot()
                    if self._tvs.realtime is False:      # 15분 지연 = 쿠키 만료 → 쓰지 않음 (토스만)
                        raise RuntimeError("실시간 아님 (15분 지연) — 쿠키 만료? .env TV_SESSIONID 다시 넣기")
                    self._tv = (time.time(), snap)
                    self._trig_feed(snap, now, session, store)       # 연구용 기록만 — 실패해도 TV 루프·감시·알림에 영향 없음
                    try:
                        self._tv_gap_scan(snap, now, session)        # LS 시세가 없는 시간(미국 17~20시)의 거래 터짐
                    except Exception as e:
                        log.debug("트레이딩뷰 공백 시간 감지 실패: %s", e)
                    if fails:
                        log.info("트레이딩뷰 다시 연결 → 트레이딩뷰 + 토스 같이 씀")
                    self._tv_err, fails = "", 0
                    # 70칸 중 TV_RT_SLOTS(40)칸만 — 나머지는 토스 훑기로 막 잡힌 종목·보유·급등 이력 몫 (11/12: 70칸 다 쓰니 들락날락)
                    hot = tvscan.hot_list(snap, self.universe, self._sweep_min_dollar(now), getattr(self, "_lowpri", None),
                                          top=self.TV_RT_SLOTS)
                    self._tv_hot = hot
                    try:
                        self._tv_promote(now, [s for s in hot if s not in self._rt_syms], store)
                    except Exception as e:               # DB 잠김 등은 트레이딩뷰 실패가 아님
                        log.debug("트레이딩뷰 편입 기록 실패: %s", e)
            except Exception as e:
                # 막힐 조짐(실패·지연·429/403)이면 바로 토스로: 트레이딩뷰 순서·거래대금을 비우면 훑기·구독은 토스 기준으로만 돈다
                fails += 1
                self._tv_err = str(e)[:160]
                self._tv, self._tv_hot = None, []
                code = getattr(getattr(e, "response", None), "status_code", None)
                cookie_bad = code in (401, 403) or "실시간 아님" in self._tv_err
                if cookie_bad and self.notifier:         # 쿠키 문제는 사람이 다시 넣어야 함 → 텔레그램 (6시간에 한 번)
                    self.notifier.send("⚠️ 트레이딩뷰 쿠키가 안 돼요 (" + ("로그인 거부" if code in (401, 403) else "15분 지연으로 바뀜") +
                                       ")\n지금은 토스만으로 감시 중이에요.\n"
                                       "크롬 tradingview.com 로그인 → F12 → Application → Cookies 에서 sessionid · sessionid_sign 을 "
                                       "다시 복사해 .env 의 TV_SESSIONID · TV_SESSIONID_SIGN 에 넣고 수집기를 다시 켜 주세요.",
                                       key="tv_cookie", every=6 * 3600)
                elif code == 429 and self.notifier:
                    self.notifier.send("⚠️ 트레이딩뷰가 조회를 막았어요 (너무 자주 조회). 10분 쉬고 그동안 토스만 써요.",
                                       key="tv_429", every=6 * 3600)
                if code in (401, 403, 429) or fails >= 5:
                    pause_until = time.time() + 600     # 10분 쉼 (계정 보호)
                    log.warning("트레이딩뷰 %s → 10분 쉬고 그동안 토스만 씀 (%s)", code or f"{fails}번 연속 실패", self._tv_err)
                    fails = 0
                elif fails == 1:
                    log.warning("트레이딩뷰 조회 실패 → 이번엔 토스만: %s", self._tv_err)
            time.sleep(max(1.0, self.cfg.tv_scan_seconds - (time.time() - t0)))

    @staticmethod
    def _ls_gap(now: datetime, session: str) -> bool:
        """LS 가 시세를 안 주는 시간: 미국 동부 17:00~20:00 (LS 하루는 20:00 시작 ~ 다음 날 17:00 끝 — g3203 s_time/e_time).
        그 사이에도 애프터마켓 거래는 계속돼서 트레이딩뷰만 데이터가 있다."""
        if session != AFTER:
            return False
        return 17 <= now.astimezone(ET).hour < 20

    def _tv_gap_scan(self, snap: dict, now: datetime, session: str, t: float | None = None) -> list[str]:
        """LS 공백 시간에는 웹소켓 체결이 없어 '실시간 거래 터짐'이 안 뜬다 → 트레이딩뷰 스냅샷(10초)의 누적 거래량 증가로 대신 잡는다.
        최근 약 60초 동안 거래대금이 세션 기준(rt_min_dollar_by_session['AFTER'])을 넘고, 회전율이 rt_min_turnover 이상이거나
        거래대금이 rt_min_dollar 이상이면 실시간 처리 큐로 보내 기존 거래 터짐 알림과 같은 경로로 알린다 (같은 종목 재알림 간격은 거기서)."""
        if not getattr(self.cfg, "tv_gap_alerts", True) or not self._ls_gap(now, session):
            self._tvg_hist = []
            return []
        t = time.time() if t is None else t
        hist = getattr(self, "_tvg_hist", None)
        if hist is None:
            hist = self._tvg_hist = []
        cur = {k: ((d.get("vol") or 0) + (d.get("post_vol") or 0), d.get("px") or 0) for k, d in snap.items()}
        hist.append((t, cur))
        del hist[:max(0, len(hist) - 10)]
        old = [h for h in hist if t - h[0] >= 50]
        if not old:
            return []                                    # 약 1분치 비교 대상이 쌓일 때까지
        base = old[-1]
        need = self.cfg.rt_min_dollar_by_session.get("AFTER", self.cfg.rt_min_dollar_after)
        hits = []
        for sym, (vol, px) in cur.items():
            if sym not in self.universe or not px or sym not in base[1]:
                continue
            dv = vol - base[1][sym][0]
            d60 = dv * px
            if dv <= 0 or d60 < need:
                continue
            sh = (getattr(self, "_rt_shares", None) or {}).get(sym)
            turn = dv / sh * 100 if sh else None
            if not (d60 >= self.cfg.rt_min_dollar or (turn is not None and self.cfg.rt_min_turnover <= turn <= 1000)):
                continue
            hits.append((d60, sym, dv, px))
        hits.sort(reverse=True)
        out = []
        for d60, sym, dv, px in hits[:5]:
            self._rt_q.put(("burst", sym, d60, dv, px))
            out.append(sym)
        if out:
            log.info("트레이딩뷰 공백 시간 거래 터짐(LS 시세 없음): %s", ", ".join(out))
        return out

    def _tv_promote(self, now: datetime, new: list[str], store) -> None:
        if not new:
            if getattr(self, "_tv_hot", None):
                self._rt_set(list(self._rt_syms))        # 순서만 바뀜
            return
        t = time.time()
        d0 = store.query("SELECT MAX(d0) FROM precursor_daily")
        d0 = d0[0][0] if d0 else None
        if d0 and self._fast_hot[0] != d0:
            self._fast_hot = (d0, set())
        seen = getattr(self, "_fast_seen", None)
        if seen is None:
            seen = self._fast_seen = {}
        for s in new:
            seen[s] = t
            self._fast_hot[1].add(s)
            self._promote(s, now)
        self._rt_set(list(self._rt_syms))
        for s in new:
            if d0 and not store.query("SELECT 1 FROM precursor_daily WHERE d0=? AND symbol=?", (d0, s)):
                row = self._precursor_row(s, d0, store, src="fast")
                if row:
                    store.put_precursor_daily([row])
        log.info("트레이딩뷰: 지금 거래대금 붙음 → 실시간 구독 %s", ", ".join(new[:10]))

    def _sweep_loop(self) -> None:
        store = Store(self.cfg.db_path)                  # 스레드 전용 연결
        while True:
            t0 = time.time()
            try:
                now = self.clock()
                trade_date, session = self.cal.classify(now)
                if session in (DAY, PRE, REGULAR) and self.universe:
                    self.price_sweep(now, trade_date, session, store)
                elif session == AFTER and self.universe:
                    self.after_price_sweep(now, store)
            except Exception as e:
                log.warning("현재가 훑기 실패: %s", str(e)[:160])
            time.sleep(max(0.5, self.cfg.price_sweep_seconds - (time.time() - t0)))

    def after_price_sweep(self, now: datetime, store: Store) -> None:
        tv = getattr(self, "_tv", None)
        if not tv or time.time() - tv[0] >= 30 or not tv[1]:
            return
        leaders = set((getattr(self, "_tv_hot", None) or [])[:4])
        rows = []
        for symbol, data in tv[1].items():
            if symbol in leaders or symbol not in self.universe:
                continue
            try:
                price = float(data["px"])
            except (KeyError, TypeError, ValueError):
                continue
            if price > 0:
                rows.append({"symbol": symbol, "ts": iso(now), "last": price})
        if rows:
            store.put_price_now(rows)

    def price_sweep(self, now: datetime, trade_date, session: str, store=None, prices=None) -> list[str]:
        """전 종목 현재가 → 약 1분 전보다 +3% 이거나 전날 대비 +20% 를 막 넘은(천천히 오름) 종목 중 구독 안 한 것 → 실시간 구독.
        → 새로 올린 종목. 판단은 메모리만, 천천히 오름 확인(1분봉 API·알림)은 실시간 작업 큐로."""
        store = store or self.store
        t = time.time()
        ps = prices if prices is not None else self.c.prices(sorted(self.universe))
        if prices is None:                               # 구독 밖 종목 가격은 트레이딩뷰 스냅샷(10초)으로 (웹소켓 값이 있으면 그게 우선)
            tv_ = getattr(self, "_tv", None)
            if tv_ and time.time() - tv_[0] < 30 and tv_[1]:
                live = {p["symbol"] for p in ps if p.get("timestamp")}
                ps = [p for p in ps if p["symbol"] in live] + [
                    {"symbol": s_, "lastPrice": d_["px"], "timestamp": None} for s_, d_ in tv_[1].items()
                    if s_ in self.universe and s_ not in live]
        cur = {p["symbol"]: float(p["lastPrice"]) for p in ps if p.get("lastPrice")}
        if prices is None and cur:                       # 대시보드 등락률용 지금 가격 (3초마다)
            try:
                ts_ = iso(now)
                store.put_price_now([{"symbol": k, "ts": ts_, "last": v} for k, v in cur.items()])
            except Exception as e:
                log.debug("price_now 기록 실패: %s", e)
        hist = getattr(self, "_sweep_hist", None)
        if hist is None:
            hist = self._sweep_hist = []
        old = [h for h in hist if t - h[0] >= 50]
        base = old[-1][1] if old else (hist[0][1] if hist else {})
        if old:
            del hist[:len(old) - 1]
        hist.append((t, cur))
        pend = getattr(self, "_sweep_pend", None)
        if pend is None:
            pend = self._sweep_pend = {}
        for s in [s for s, f in pend.items() if t - f[0] > self.SWEEP_CONFIRM_SEC]:
            del pend[s]
        low = getattr(self, "_lowpri", None) or set()
        movers = []
        for s, px in cur.items():
            a = base.get(s)
            if not a or px < self.SWEEP_MIN_PX:
                continue
            if session in (PRE, REGULAR) and self._slow_cross(trade_date, s, px, a):
                self._rt_q.put(("slow", s, px, trade_date, session))
                movers.append(s)
                pend.pop(s, None)
                continue
            f = pend.get(s)
            if f:
                keep = 1 - max(100 - self.SWEEP_HOLD_KEEP * 100, 2 * _tick(f[1]) / f[1] * 100) / 100
                if px < f[1] * keep:                               # 30초 안에 되돌아감 (−2% 와 호가 2칸 중 큰 것) → 반짝 튄 것
                    del pend[s]
                elif t - f[0] >= self.SWEEP_HOLD_SEC:              # 30초 버팀 → 거래대금 확인 단계로
                    del pend[s]
                    movers.append(s)
            elif (px / a - 1) * 100 >= max(self.SWEEP_UP, 3 * _tick(a) / a * 100):   # +3% 와 호가 3칸 중 큰 것
                if s in low:                                       # 뒷순위(시총 큼·평소 거래 없음): 전날 대비 +10%↑ 일 때만
                    pc = self._prev_close(s)
                    if pc and px < pc * (1 + self.LOWPRI_DAY_UP / 100):
                        continue
                pend[s] = (t, px)
        probe = getattr(self, "_sweep_probe", None)
        if probe is None:
            probe = self._sweep_probe = {}
        added = [s for s in movers if s not in self._rt_syms and s not in probe]
        for s in added:
            probe[s] = t                                 # 웹소켓 구독만 (목록·'새로 잡힘'엔 아직 안 올림)
        # 11/12: 체결 한 번에 10% 뛰는 종목이 많아 가격만으론 모른다 → 구독 뒤 웹소켓 대금이 세션 기준을 넘어야 '잡힘'
        need = self._sweep_min_dollar(now)
        new, gone = [], []
        for s, t0 in list(probe.items()):
            got = sum(v for k, v in (self._rt_dmin.get(s) or {}).items() if k >= int(t0 // 60))
            got = max(got, self._tv_dollar(s))           # 트레이딩뷰 지금 1분봉 거래대금 (있으면 2분 안 기다림)
            if got >= need:
                new.append(s)
                del probe[s]
            elif t - t0 > self.RT_TRIAL_SEC:
                gone.append(s)
                del probe[s]
        if added or gone:
            self._rt_set(list(self._rt_syms))
        if gone:
            log.info("현재가 훑기: %d초 안에 거래대금 $%.0f 못 채움 → 제외 %s", self.RT_TRIAL_SEC, need, ", ".join(gone[:10]))
        if not new:
            return []
        seen = getattr(self, "_fast_seen", None)
        if seen is None:
            seen = self._fast_seen = {}
        for s in new:
            seen[s] = t                                  # 구독 순서 맨 앞 (방금 본 종목)
            self._fast_hot[1].add(s)
            self._promote(s, now)
        self._rt_set(list(self._rt_syms))
        d0 = store.query("SELECT MAX(d0) FROM precursor_daily")
        d0 = d0[0][0] if d0 else None
        for s in new:                                    # 1분 감시·가상 매매용 일봉 점수 (없으면)
            if d0 and not store.query("SELECT 1 FROM precursor_daily WHERE d0=? AND symbol=?", (d0, s)):
                row = self._precursor_row(s, d0, store, src="fast")
                if row:
                    store.put_precursor_daily([row])
        log.info("현재가 훑기: 움직임 + 거래대금 $%.0f 확인 → 잡힘 %s", need, ", ".join(new[:10]))
        return new

    def fast_scan(self, now: datetime, trade_date, session: str, store=None) -> list[str]:
        """거래대금·거래량 실시간 랭킹(시장·토스) 상위에 있는데 아직 구독 안 한 유니버스 종목 → 실시간 구독에 넣는다. → 새로 넣은 종목."""
        store = store or self.store
        d0 = store.query("SELECT MAX(d0) FROM precursor_daily")
        if not d0 or not d0[0][0]:
            return []
        d0 = d0[0][0]
        if self._fast_hot[0] != d0:
            self._fast_hot = (d0, set())
        seen = []
        tv = getattr(self, "_tv", None)                  # 트레이딩뷰 전 종목 스냅샷(30초 이내)이 있으면 순위 원천으로 (구독 밖 급등주도 보임)
        tvsnap = tv[1] if tv and time.time() - tv[0] < 30 and tv[1] else None
        for type_ in ("MARKET_TRADING_AMOUNT", "MARKET_TRADING_VOLUME", "TOP_GAINERS", "TURNOVER"):
            try:
                reslist = self._rank_results(type_, now, tvsnap)
            except Exception as e:
                log.debug("랭킹 실패 %s: %s", type_, e)
                continue
            for res in reslist:                          # 트레이딩뷰 순위 + LS 시장 전체 순위(g3112) 둘 다 (먼저 본 종목부터)
                for r in res.get("rankings", [])[:50]:
                    s = r.get("symbol")
                    if s in self.universe and s not in seen:
                        seen.append(s)
        last = getattr(self, "_fast_seen", None)
        if last is None:
            last = self._fast_seen = {}
        tnow = time.time()
        for s in seen:
            last[s] = tnow                               # 지금 순위에 있는 종목 = 방금 본 시각
        new = [s for s in seen if s not in self._rt_syms and s not in self._fast_hot[1]]
        dropped = [s for s in seen if s not in self._rt_syms and s in self._fast_hot[1]]   # 순위에 다시 떴는데 칸에서 밀려나 있던 종목
        if new or dropped:
            self._fast_hot[1].update(new)
            for s in new:
                self._promote(s, now)
            self._rt_set(list(self._rt_syms))
            for s in new:                                # 1분 감시·가상 매매용 일봉 점수 (없으면)
                if not store.query("SELECT 1 FROM precursor_daily WHERE d0=? AND symbol=?", (d0, s)):
                    row = self._precursor_row(s, d0, store, src="fast")
                    if row:
                        store.put_precursor_daily([row])
            if new:
                log.info("랭킹 새로 든 종목 → 실시간 구독: %s", ", ".join(new[:10]))
        return new

    def _fast_confirm(self, now, trade_date, session, store, d0, sym, pc, check: bool = True, tags=None) -> bool:
        from ..precursor import alert_grade, live, tier
        from ..vstrat import in_hours
        try:
            cs = (self.c.candles(sym, "1m", 200) or {}).get("candles", [])
        except Exception as e:
            log.debug("빠른 확인 1분봉 실패 %s: %s", sym, e)
            return False
        bars = sorted((iso(datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00"))), float(cd["openPrice"]),
                       float(cd["highPrice"]), float(cd["lowPrice"]), float(cd["closePrice"]), float(cd["volume"])) for cd in cs)
        day_start = self.cal.bounds(trade_date, DAY)
        start = iso(day_start[0]) if day_start else iso(now - timedelta(hours=12))
        today = [b for b in bars if b[0] >= start]
        if len(today) < 2:
            return False
        sh = store.query("SELECT shares FROM stock_info WHERE symbol=?", (sym,))
        shares = sh[0][0] if sh and sh[0][0] else None
        last2 = today[-2:]
        d2, v2 = sum(b[4] * b[5] for b in last2), sum(b[5] for b in last2)
        if check and not (d2 >= 5e4 or (shares and 0.5 <= v2 / shares * 100 <= 1000)):
            return False                                 # 거래가 얇음
        self._fast_hot[1].add(sym)                       # 다음 1분 감시·가상 매매에 넣는다
        self._promote(sym, now)
        if self._alerted(store, d0, sym, start):         # 오늘 이미 알림 → 눌렸다 다시 붙는 거면 재가속 알림
            self._reaccel_check(store, now, session, d0, sym, today, pc, shares, start)
            return True
        row = store.query("SELECT symbol, score, signals, metrics, close FROM precursor_daily WHERE d0=? AND symbol=?", (d0, sym))
        if not row:
            new = self._precursor_row(sym, d0, store, src="fast")
            if new:
                store.put_precursor_daily([new])
                row = [(sym, new["score"], new["signals"], new["metrics"], new["close"])]
        _, score, sig, met, _ = row[0] if row else (sym, 0, "[]", "{}", pc)
        dm = json.loads(met or "{}")
        lv = live(today, pc, now, shares)
        lv["signals"].append("burst")
        lv["metrics"]["session"] = session
        t_ = tier(dm, shares, pc)
        lv["metrics"]["grade"], lv["metrics"]["grade_why"] = alert_grade(iso(now), t_, pc, dm.get("vol_ratio"))
        store.put_precursor_live([{"d0": d0, "symbol": sym, "ts": iso(now), "signals": json.dumps(lv["signals"]),
                                   "metrics": json.dumps(lv["metrics"]), "alerted": iso(now)}])
        self._alert(store, now, session, sym, score, sig, met, lv, t_, tags or ["빠른 포착"])
        if self.cfg.vsignal and session != AFTER:          # 가상 매매 전략도 지금 바로 (지정가 주문·바로 매수)
            try:
                self._vtrade(now, d0, sym, score, pc, today, shares, session, start, store)
                self._vopen_refresh(store)
            except Exception as e:
                log.warning("실시간 가상 매매 실패 %s: %s", sym, str(e)[:120])
        return True

    # ---------- 가상 매수·매도 (알림만, 실제 주문 없음) ----------
    def _day_bars(self, sym: str, recent: list[tuple], start: str) -> list[tuple]:
        """그날 데이마켓 첫 봉부터의 1분봉 (VWAP 용). 최근 200분으로 모자라면 앞쪽을 한 번 받아 두고, 이후엔 이어 붙인다."""
        have = self._day_cache.get(sym)
        if have and have[0] == start:
            merged = {b[0]: b for b in have[1]}
        elif recent and recent[0][0] <= start:
            merged = {}
        else:
            merged, before = {}, (recent[0][0] if recent else None)
            for _ in range(8):
                try:
                    res = self.c.candles(sym, "1m", 200, before) or {}
                except Exception as e:
                    log.debug("1분봉 앞쪽 실패 %s: %s", sym, e)
                    break
                page = res.get("candles", [])
                for cd in page:
                    ts = iso(datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00")))
                    merged[ts] = (ts, float(cd["openPrice"]), float(cd["highPrice"]), float(cd["lowPrice"]),
                                  float(cd["closePrice"]), float(cd["volume"]))
                before = res.get("nextBefore")
                if not page or not before or min(merged) <= start:
                    break
        merged.update({b[0]: b for b in recent})
        bars = sorted(b for t, b in merged.items() if t >= start)
        self._day_cache[sym] = (start, bars)
        return bars

    def _vtrade(self, now, d0, sym, score, prev_close, today, shares, session, start=None, store=None) -> None:
        """전략마다 종목당 하루 한 번: 신호 → 가상 지정가(ORDER) → 닿으면 체결(OPEN), 바로 사는 전략은 곧장 OPEN.
        방금(최근 3분) 일어난 것만 새로 기록한다 (수집기가 늦게 켜졌을 때 지난 신호로 사지 않게)."""
        from ..vstrat import STRATEGIES, plan, signal_k
        store = store or self.store
        on = self._settings.get()["strategies"]
        strats = [(k, STRATEGIES[k]) for k in self.cfg.vsignal_strategies if k in STRATEGIES and on.get(k, True)]
        state = {r[0]: (r[1], r[2]) for r in store.query(
            "SELECT strat, id, status FROM vsignals WHERE symbol=? AND d0=? AND strat IS NOT NULL ORDER BY id", (sym, d0))}
        live = [(k, st) for k, st in strats if k not in state or state[k][1] == "ORDER"]
        if not live or (not state and signal_k(today, prev_close, shares) is None):
            return
        if start and self.c:
            today = self._day_bars(sym, today, start)    # VWAP·신호는 그날 첫 봉부터
        fresh = lambda k: k is not None and k >= len(today) - 3
        for key, st in live:
            p = plan(today, prev_close, shares, st)
            if not p or p.get("waiting"):
                continue
            if key not in state:
                if not fresh(p["trig_k"]) and not fresh(p["fill_k"]):
                    continue
                b = today[p["trig_k"]]
                turn_v = b[5] / shares * 100 if shares else None
                turn = f" · 1분 회전율 {turn_v:.2f}%" if turn_v is not None and turn_v < 1 else \
                    f" · 1분 회전율 {turn_v:.1f}%" if turn_v is not None else ""
                reason = (f"1분 거래대금 ${b[4] * b[5] / 1e3:.0f}K{turn} · {datetime.fromisoformat(b[0]).astimezone(ET):%H:%M} ET"
                          f" · 신호가 {b[4]:.4g} (전날 대비 {(b[4] / prev_close - 1) * 100:+.0f}%) · 전조 {score}점")
                filled = p["fill_k"] is not None
                f = today[p["fill_k"]] if filled else None
                with store.db:
                    c = store.db.execute(
                        "INSERT INTO vsignals (symbol, d0, opened, session, entry, score, reason, status, high, low, last, tp, sl, strat) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (sym, d0, f[0] if filled else b[0], session, p["limit"], score, reason, "OPEN" if filled else "ORDER",
                         p["limit"], min(f[3], p["limit"]) if filled and st["entry"] in ("vwap", "signal", "high") else p["limit"], today[-1][4],
                         st["tp"], st["sl"], key))
                self._vnotify("buy" if filled else "order", c.lastrowid, session, store)
                continue
            vid = state[key][0]
            if p["fill_k"] is not None:
                f = today[p["fill_k"]]
                with store.db:
                    store.db.execute("UPDATE vsignals SET status='OPEN', opened=?, entry=?, high=?, low=?, last=? WHERE id=?",
                                          (f[0], p["fill_px"], p["fill_px"], min(f[3], p["fill_px"]), f[4], vid))
                self._vnotify("buy", vid, session, store)
            else:
                with store.db:                      # 지정가는 기준(VWAP·고점)을 따라 움직인다
                    store.db.execute("UPDATE vsignals SET entry=?, high=?, low=?, last=? WHERE id=?",
                                          (p["limit"], p["limit"], p["limit"], today[-1][4], vid))

    # ---------- 오늘 급등 후보 (11/15): 전날까지 일봉 점수 5점↑ → 실시간 감시 앞쪽 + 텔레그램 목록 (거래일마다 한 번) ----------
    NCAND_RT_MAX = 30                # 실시간 칸에 앞쪽으로 넣을 후보 수 (점수 높은 순)
    NCAND_ROT = 30                   # 감시 순환 칸(45) 중 후보 몫
    NCAND_SEND_MAX = 15              # 텔레그램에 보여 줄 수

    def night_cands(self, now: datetime) -> bool:
        """거래일이 바뀌면 한 번 (뒤에서): nightscore.candidates → self._ncands, 알림. → 시작했나."""
        from ..alertperf import trade_day
        d = trade_day(now)
        if getattr(self, "_ncand_d", None) == d:
            return False
        th = getattr(self, "_ncand_thread", None)
        if th and th.is_alive():
            return False
        last = getattr(self, "_ncand_try", None)
        if last and now - last < timedelta(minutes=10):
            return False
        self._ncand_try = now
        import threading
        self._ncand_thread = threading.Thread(target=self._night_cands_job, args=(d,), name="night_cands", daemon=True)
        self._ncand_thread.start()
        return True

    def _night_cands_job(self, d: str) -> list[dict]:
        import sqlite3
        from .. import nightscore
        from .store import ro_uri
        con = sqlite3.connect(ro_uri(self.cfg.db_path), uri=True, timeout=30)
        try:
            q = lambda sql, a=(): con.execute(sql, a).fetchall()
            if not q("SELECT 1 FROM daily_bars WHERE d < ? AND d >= date(?, '-5 days') LIMIT 1", (d, d)):
                return []                                   # 전날 일봉이 아직 없음 → 10분 뒤 다시
            model = None
            try:                                            # 일봉 모델: 새 거래일마다 다시 학습 (~20초), 실패하면 모양 점수 순
                model = nightscore.load_model(self.cfg.db_path)
                if nightscore.needs_train(self.cfg.db_path, d):
                    model = nightscore.train(q, self.cfg.db_path, d) or model
                    if model:
                        log.info("오늘 급등 후보 모델 학습 (사용 %s): %s", model.get("mode"), model.get("compare"))
            except Exception as e:
                log.warning("오늘 급등 후보 모델 실패 (모양 점수로): %s", e)
            cs = nightscore.rank(q, d, symbols=list(self.universe) or None, model=model)
        finally:
            con.close()
        if not model:
            cs = [r for r in cs if r["score"] >= nightscore.MIN_SCORE]
        self._ncands = [r["symbol"] for r in cs[:nightscore.WIDE]]
        self._ncand_d = d
        log.info("오늘 급등 후보 %s: 앞쪽 %d종목 (%s)", d, len(self._ncands), "모델" if model else "모양 점수 5점↑")
        if cs and self.notifier and self._on("night_cands"):
            self.notifier.send(self._night_cands_text(d, cs, model))
        return cs

    def _night_cands_text(self, d: str, cs: list[dict], model: dict | None = None) -> str:
        from .. import nightscore
        from ..trading.messages import px
        m = (model or {}).get("metrics") or {}
        if m:
            head = (f"🔭 오늘 급등 후보 {d} · 일봉 모델 상위 {self.NCAND_SEND_MAX}\n"
                    f"최근 {nightscore.HOLDOUT_DAYS}거래일 성적: 그날 2배 간 급등주 중 상위 {self.NCAND_SEND_MAX}에 {m[15]['recall']}% "
                    f"(하루 {m[15]['per_day']:.1f}개꼴) · 상위 {nightscore.WIDE}에 {m[nightscore.WIDE]['recall']}%")
        else:
            head = (f"🔭 오늘 급등 후보 {d} · {len(cs)}종목 (일봉 모양 점수 5점↑)\n"
                    f"과거: 5~6점 그날 2배 {nightscore.P2X[5]}% · 7점↑ {nightscore.P2X[7]:.0f}% (평소 0.15%)")
        lines = [head, f"상위 {nightscore.WIDE}종목은 감시 앞쪽에 — 사라는 뜻 아님, 움직이면 알림으로 따로 옴", ""]
        for i, r in enumerate(cs[:self.NCAND_SEND_MAX], 1):
            name = (self.universe.get(r["symbol"]) or {}).get("name") or ""
            name = name if len(name) <= 16 else name[:15] + "…"
            lines.append(f"{i}. {r['symbol']} · {px(r['pc'])} {name}".rstrip())
            lines.append(f"   {' · '.join(r['why'][:4])}" + (f" (−{' · '.join(r['minus'])})" if r["minus"] else ""))
        lt = nightscore.learn_text(model)
        if lt:
            lines += ["", lt]
        return "\n".join(lines)

    # ---------- 데이마켓 후보 (11/10): 한국 낮 12시 데이마켓 모델 상위 12개 → 알림 + 가상 매수 (전략 M1) ----------
    # 11/15: '데이마켓에 사서 밤에 판다' 구조를 버리면서 기본 꺼짐 (설정 strategies.M1 = true 로만 켬)
    DM_FILL_MAX = 900                # 그 시각 1분봉을 채울 종목 수 상한 (전날 종가 뒤 거래가 있었던 종목, 일봉 모델 확률 순)

    def model_picks(self, now: datetime) -> bool:
        """데이마켓 중 전날 22:00 ET 가 지나면 하루 한 번: 1분봉 채우기 → 점수 → 알림·가상 매수 (뒤에서). → 시작했나."""
        from .. import rankmodel
        from ..alertperf import trade_day
        st = self._settings.get()
        if not (st["strategies"].get("M1", False) or st["alerts"].get("dm_pick", False)):   # 11/16: 알림(dm_pick)만 켜도 12시 후보는 보냄 (가상 매수는 M1 일 때만)
            return False
        th = getattr(self, "_mpick_thread", None)
        if th and th.is_alive():
            return False
        d = trade_day(now)
        if getattr(self, "_mpick_d", None) == d:
            return False
        last_try = getattr(self, "_mpick_try", None)
        if last_try and now - last_try < timedelta(minutes=10):
            return False
        d0 = (self.store.query("SELECT MAX(d) FROM daily_bars WHERE d < ?", (d,)) or [[None]])[0][0]
        if not d0:
            return False
        T, b1 = rankmodel.dm_time(d0, d), rankmodel.night_window(d0, d)[2]
        t = iso(now)
        if t < T or t >= b1:
            return False
        if st["strategies"].get("M1", False) and self.store.query("SELECT 1 FROM vsignals WHERE d0=? AND strat='M1' LIMIT 1", (d0,)):
            self._mpick_d = d
            return False
        self._mpick_try = now
        import threading
        self._mpick_thread = threading.Thread(target=self._model_picks_job, args=(now, d0, d), name="model_picks", daemon=True)
        self._mpick_thread.start()
        return True

    def _model_picks_job(self, now: datetime, d0: str, d: str, store=None, fill: bool = True) -> list[dict]:
        import sqlite3
        from .. import rankmodel
        from .store import ro_uri
        store = store or Store(self.cfg.db_path)
        db = self.cfg.db_path
        a0 = rankmodel.night_window(d0, d)[0]
        T = rankmodel.dm_time(d0, d)
        if fill and self.c:                              # 학습 데이터처럼 그 시각까지 1분봉을 채운다 (평소엔 감시 종목만 30분마다)
            pcs = dict(store.query("SELECT symbol, close FROM daily_bars WHERE d=?", (d0,)))
            cur = dict(store.query("SELECT symbol, last FROM price_now"))
            traded = [s for s in self.universe if pcs.get(s) and cur.get(s) and abs(cur[s] / pcs[s] - 1) > 1e-6]
            try:
                pr = rankmodel.probs(db, d0) or {}
            except Exception:
                pr = {}
            traded.sort(key=lambda s: -(pr.get(s) or 0))
            n = 0
            for s in traded[:self.DM_FILL_MAX]:
                have = store.query("SELECT MAX(ts) FROM bars_1m WHERE symbol=? AND ts>=? AND ts<?", (s, a0, T))
                since = have[0][0] if have and have[0][0] else a0
                before, rows = datetime.fromisoformat(T).isoformat(timespec="milliseconds"), []   # anatomy.fetch_day 와 같은 형식
                for _ in range(4):
                    try:
                        res = self.c.candles(s, "1m", 200, before) or {}
                    except Exception as e:
                        log.debug("데이마켓 후보 1분봉 실패 %s: %s", s, e)
                        break
                    page = res.get("candles", [])
                    for cd in page:
                        end = datetime.fromisoformat(cd["timestamp"].replace("Z", "+00:00"))
                        ts = iso(end)
                        if ts <= since or ts >= T:
                            continue
                        dd, sess = self.cal.classify(end - timedelta(seconds=30))
                        rows.append({"symbol": s, "ts": ts, "trade_date": dd.isoformat() if dd else None, "session": sess,
                                     "open": float(cd["openPrice"]), "high": float(cd["highPrice"]), "low": float(cd["lowPrice"]),
                                     "close": float(cd["closePrice"]), "volume": float(cd["volume"])})
                    before = res.get("nextBefore")
                    if not page or not before or iso(datetime.fromisoformat(page[-1]["timestamp"].replace("Z", "+00:00"))) <= since:
                        break
                if rows:
                    store.put_bars(rows)
                    n += 1
            log.info("데이마켓 후보: 1분봉 채움 %d/%d종목", n, min(len(traded), self.DM_FILL_MAX))
        con = sqlite3.connect(ro_uri(db), uri=True)
        con.row_factory = sqlite3.Row
        try:
            sc = rankmodel.score_night(lambda sql, a=(): [dict(r) for r in con.execute(sql, a).fetchall()], db, d0, d,
                                       rankmodel.DM_BACK_H, rankmodel.dm_path(db))
        finally:
            con.close()
        if sc is None:
            log.info("데이마켓 후보: 모델이 아직 없음 (학습 뒤 다시)")
            return []
        self._mpick_d = d
        picks = sc[:rankmodel.TOP]
        cut = (datetime.fromisoformat(T) - timedelta(minutes=rankmodel.DM_FRESH_MIN)).isoformat()
        cur = dict(store.query("SELECT symbol, last FROM price_now"))
        t = self.clock()
        m1_on = self._settings.get()["strategies"].get("M1", False)      # 가상 매수는 M1 이 켜져 있을 때만
        for r in picks:
            r["fresh"] = bool(r.get("last_ts") and r["last_ts"] >= cut)
            r["entry"] = cur.get(r["symbol"]) or r["price"]
            if not r["fresh"] or not r["entry"] or not m1_on:
                continue
            reason = (f"데이마켓 후보 {picks.index(r) + 1}위 · +20% 더 갈 확률 {r['prob']:.0f}% · 전날 종가 대비 "
                      f"{(r['entry'] / r['close'] - 1) * 100:+.0f}%")
            with store.db:
                c = store.db.execute(
                    "INSERT INTO vsignals (symbol, d0, opened, session, entry, score, reason, status, high, low, last, tp, sl, strat) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (r["symbol"], d0, iso(t), DAY, r["entry"], round(r["prob"]), reason, "OPEN", r["entry"], r["entry"],
                     r["entry"], 20.0, 15.0, "M1"))
            r["vid"] = c.lastrowid
            log.info("가상 매수 체결 %s $%.4g (%s)", r["symbol"], r["entry"], reason)
        if self.notifier and self._on("dm_pick"):           # 가상 매매 알림과 따로 켜고 끈다
            self.notifier.send(self._model_picks_text(picks))
        return picks

    def _model_picks_text(self, picks: list[dict]) -> str:
        """휴대폰에서 읽기 쉽게: 산 것 / 거래 없어 건너뛴 것을 나눠, 종목마다 2줄 (코드·확률 / 이름·가격·전날 대비)."""
        from ..trading.messages import px
        from zoneinfo import ZoneInfo
        kst = ZoneInfo("Asia/Seoul")
        t = self.clock().astimezone(kst)

        def row(i, r):
            name = (self.universe.get(r["symbol"]) or {}).get("name") or ""
            name = name if len(name) <= 16 else name[:15] + "…"
            chg = ""
            if r.get("close") and r.get("entry"):
                c = (r["entry"] / r["close"] - 1) * 100
                chg = f" ({'+' if c >= 0 else '−'}{abs(c):.0f}%)"
            return [f"{i:>2}. {r['symbol']}  {px(r['entry'])}{chg} · 확률 {r['prob']:.0f}%", f"      {name}".rstrip()]

        bought = [(i, r) for i, r in enumerate(picks, 1) if r.get("vid")]
        live = [(i, r) for i, r in enumerate(picks, 1) if not r.get("vid") and r.get("fresh")]       # 알림만(M1 꺼짐): 거래 있는 후보
        skip = [(i, r) for i, r in enumerate(picks, 1) if not r.get("vid") and not r.get("fresh")]
        L = [f"🌞 데이마켓 후보 TOP {len(picks)}", f"{t.month}/{t.day}({'월화수목금토일'[t.weekday()]}) 한국 {t:%H:%M} · 정규장 +20% 갈 확률 순", ""]
        if bought:
            label = "모의매매 신호" if self._paper_alert_limit_active({"strat": "M1"}) else "가상 매수"
            L.append(f"🧪 {label} {len(bought)}종목")
            for i, r in bought:
                L += row(i, r)
            L.append("")
        if live:
            L.append(f"📈 최근 1시간 안에 거래된 {len(live)}종목")
            for i, r in live:
                L += row(i, r)
            L.append("")
        if skip:
            L.append(f"💤 최근 1시간 거래 없어 건너뜀 {len(skip)}종목")
            for i, r in skip:
                last = r.get("last_ts")
                when = f" · 마지막 거래 {datetime.fromisoformat(last).astimezone(kst):%H:%M}" if last else ""
                L += [row(i, r)[0], row(i, r)[1] + when]
            L.append("")
        if bought:
            L += ["📋 익절 +20% · 손절 −15% · 정규장 마감 정리", "실제 주문 아님 · 과거 1건 평균 +3.9% (171건) · 보장 아님"]
        else:
            L += ["👀 알림만 · 매수 없음 (데이마켓 첫 체결가에 사면 과거 검증에서 전부 손실)", "거래 없이 멈춘 가격은 실제로 못 삼 · 보장 아님"]
        return "\n".join(L)

    def _vnotify(self, kind: str, vid: int, session: str, store=None) -> None:
        from ..precursor import vsignal_text
        from ..trading.strategies import SESSION_KO
        v = self._vrow((store or self.store).query("SELECT * FROM vsignals WHERE id=?", (vid,))[0])
        log.info("가상 %s %s $%.4g (%s)", "지정가 주문" if kind == "order" else "매수 체결", v["symbol"], v["entry"], v["reason"])
        if self._paper_alert_limit_active(v) or not self.notifier or not self._on("vtrade"):
            return
        link = self.link() if self.link else None
        name = (self.universe.get(v["symbol"]) or {}).get("name")
        self.notifier.send(vsignal_text(kind, v["symbol"], name, v, self.cfg, SESSION_KO.get(session, session)),
                           buttons=[[*([{"text": "📊 대시보드", "url": f"{link}/?s={v['symbol']}"}] if link else []),
                                     {"text": f"📋 {v['symbol']} 복사", "copy_text": {"text": v["symbol"]}}]])

    def _paper_alert_limit_active(self, v: dict) -> bool:
        """A1/M1 신호가 paper 전략에 연결되면 중복 가상 체결 알림을 숨긴다."""
        root = getattr(self, "root_cfg", None)
        trading = getattr(root, "trading", None)
        strategy = {"A1": "alert_limit", "M1": "model_pick", "D1": "deep_limit", "B1": "breakout_mimic"}.get(v.get("strat"))
        return bool(strategy and getattr(root, "mode", None) == "paper"
                    and (getattr(trading, "strategies", {}) or {}).get(strategy, {}).get("enabled"))

    @staticmethod
    def _vrow(r) -> dict:
        keys = ["id", "symbol", "d0", "opened", "session", "entry", "score", "reason", "status", "closed", "exit_price",
                "exit_reason", "high", "low", "last", "high_at", "tp", "strat", "sl"]
        return dict(zip(keys, r))

    def _last_price(self, sym: str, fallback: float | None) -> float | None:
        """현재가: 유니버스(수집기 1분 현재가) → 없으면(가격이 범위 밖으로 나가 유니버스에서 빠진 경우) prices 표의 마지막 값."""
        last = (self.universe.get(sym) or {}).get("last")
        if last:
            return last
        r = self.store.query("SELECT last FROM prices WHERE symbol=? ORDER BY ts DESC LIMIT 1", (sym,))
        return r[0][0] if r and r[0][0] else fallback

    @staticmethod
    def _a1_order_expired(v: dict, now: datetime, session: str, st: dict) -> bool:
        """A1 지정가 주문 만료. 데이마켓 주문(hold_until_session_end)은 3분이 아니라 그 세션이 끝날 때(프리장 시작)까지 둔다."""
        if v.get("session") in st.get("hold_until_session_end", ()):
            return session != v["session"]
        return now - datetime.fromisoformat(v["opened"]) >= timedelta(minutes=st["minutes"]) or session == AFTER

    def _a1_tick(self, now: datetime, session: str, store) -> None:
        """전략A·B 지정가·보유 관리 — 막히기 쉬운 메인 틱(공시 조회 등) 대신 빠른 훑기 스레드에서 2~3초마다 (스레드 전용 연결 store).
        ORDER: minutes 분이 지나면 취소, 현재가나 그 뒤 1분봉 저가가 지정가에 닿으면 체결(알림). OPEN: 익절·손절·보유기한 정리.
        B1(고점 돌파, 외부 신호 재현)도 A1 과 같은 '지정가 즉시 체결 감지' 메커니즘을 그대로 쓴다(전략 자체는 A1 과 별개)."""
        from ..vstrat import STRATEGIES

        for r in store.query("SELECT * FROM vsignals WHERE strat IN ('A1','B1') AND status IN ('ORDER','OPEN')"):
            v = self._vrow(r)
            if self._paper_alert_limit_active(v):
                continue
            st = STRATEGIES[v["strat"]]
            sym = v["symbol"]
            last = (self.universe.get(sym) or {}).get("last")
            opened = datetime.fromisoformat(v["opened"])
            if v["status"] == "OPEN":
                if last:
                    self._vupdate(store, v, last, now, session)
                continue
            if self._a1_order_expired(v, now, session, st):
                with store.db:
                    store.db.execute("UPDATE vsignals SET status='EXPIRED', closed=? WHERE id=? AND status='ORDER'", (iso(now), v["id"]))
                continue
            lo = store.query("SELECT MIN(low) FROM bars_1m WHERE symbol=? AND ts>=?", (sym, v["opened"]))
            cand = [x for x in (last, lo[0][0] if lo else None) if x]
            if cand and min(cand) <= v["entry"]:
                fill = min(v["entry"], last) if last else v["entry"]
                with store.db:
                    cur = store.db.execute(
                        "UPDATE vsignals SET status='OPEN', opened=?, entry=?, high=?, low=?, last=? WHERE id=? AND status='ORDER'",
                        (iso(now), fill, fill, min(min(cand), fill), last or fill, v["id"]))
                if cur.rowcount:
                    self._vnotify("buy", v["id"], session, store)

    def check_vsignals(self, now: datetime, session: str, eod: bool = False, older_hours: float | None = None) -> None:
        """보유 중 가상 포지션: 1분 현재가로 익절·손절 → 가상 매도 알림. eod=True(애프터장 마감)면 남은 것 모두 정리
        (older_hours 를 주면 그보다 오래된 것만 — 수집기를 다시 켰을 때)."""
        from ..precursor import vsignal_text
        from ..trading.strategies import SESSION_KO
        from ..vstrat import STRATEGIES
        with self.store.db:                              # 안 닿은 지정가 주문은 유효 시간이 지나면 취소
            for vid, opened, strat, vsess in self.store.query("SELECT id, opened, strat, session FROM vsignals WHERE status='ORDER'"):
                stdef = STRATEGIES.get(strat or "", {})
                if "hold_until_session_end" in stdef:
                    gone = self._a1_order_expired({"session": vsess, "opened": opened}, now, session, stdef)
                else:
                    gone = now - datetime.fromisoformat(opened) >= timedelta(minutes=stdef.get("minutes", 60)) or session == AFTER
                if gone or eod:
                    self.store.db.execute("UPDATE vsignals SET status='EXPIRED', closed=? WHERE id=?", (iso(now), vid))
        rows = [self._vrow(r) for r in self.store.query("SELECT * FROM vsignals WHERE status='OPEN'")]
        if older_hours is not None:
            rows = [v for v in rows if now - datetime.fromisoformat(v["opened"]) >= timedelta(hours=older_hours)]
        if eod:
            log.info("가상 포지션 정리 (%s): %d건", "애프터장 마감" if older_hours is None else f"{older_hours:g}시간 지난 것", len(rows))
        for v in rows:
            if self._paper_alert_limit_active(v):
                ttl = (getattr(getattr(self, "root_cfg", None), "trading", None)
                       .strategies.get("model_pick", {}).get("signal_ttl_seconds", 600)) if v["strat"] == "M1" else \
                    600 if v["strat"] == "D1" else 0         # D1: 체결 처리된 행을 매매 봇이 읽어 갈 시간 (10분)
                if v["strat"] == "A1" or eod or now - datetime.fromisoformat(v["opened"]) >= timedelta(seconds=ttl):
                    with self.store.db:
                        self.store.db.execute("UPDATE vsignals SET status='EXPIRED', closed=? WHERE id=? AND status='OPEN'",
                                              (iso(now), v["id"]))
                continue
            last = self._last_price(v["symbol"], v.get("last") if eod else None)
            if not last:
                continue
            self._vupdate(self.store, v, last, now, session, eod=eod)

    def _vexit(self, v: dict, last: float, hi: float, now: datetime, eod: bool = False) -> str | None:
        """정리 사유: 익절 · 손절 · 목표 근처에서 못 뚫고 밀림 · 애프터장 마감."""
        ret = (last / v["entry"] - 1) * 100
        tp, sl = v.get("tp") or 15.0, v.get("sl") or 35.0
        g = (hi / v["entry"] - 1) * 100
        if ret >= tp:
            return f"익절 +{tp:g}%"
        if ret <= -sl:
            return f"손절 −{sl:g}%"
        if v.get("strat") in ("A1", "D1"):               # 알림·깊은 눌림 지정가: 체결 뒤 hold_h 시간(또는 애프터장 마감)에 정리, 밀림 정리 없음
            from ..vstrat import STRATEGIES
            h = STRATEGIES[v["strat"]]["hold_h"]
            return f"{h}시간 뒤 정리" if eod or now - datetime.fromisoformat(v["opened"]) >= timedelta(hours=h) else None
        if v.get("strat") == "M1":                       # 데이마켓 후보: 검증 그대로 (밀림 정리 없음, 정규장 마감 정리)
            from ..alertperf import trade_day
            close_at = datetime.fromisoformat(f"{trade_day(datetime.fromisoformat(v['opened']))}T16:00").replace(tzinfo=ET)
            return "정규장 마감 정리" if now >= close_at or eod else None
        back = self.cfg.vsignal_near_back
        if back and g >= tp - self.cfg.vsignal_near_tp and ret <= g - back:
            return f"목표 근처 +{g:.1f}% 에서 밀려 정리"         # 예: 익절 +20% 인데 +19.5% 까지 갔다가 +17.5%
        if eod or now - datetime.fromisoformat(v["opened"]) >= timedelta(hours=24):
            return "애프터장 마감 정리"                       # 보유 안 함: 그날(애프터장까지) 안에 판다
        return None

    def _v_money_ok(self, store, sym: str, now: datetime) -> bool:
        """최근 5분 실제 거래대금(웹소켓, 없으면 1분봉)이 세션 기준(sweep_min_dollar) 이상인가 — 가상 익절·손절 체결 판정용."""
        need = self._sweep_min_dollar(now)
        m = int(now.timestamp() // 60)
        got = sum(x for k, x in ((getattr(self, "_rt_dmin", None) or {}).get(sym) or {}).items() if k >= m - 4)
        if got < need:
            try:
                r = store.query("SELECT SUM(close * volume) FROM bars_1m WHERE symbol=? AND ts>=?",
                                (sym, iso(now - timedelta(minutes=5))))
                got = max(got, (r[0][0] or 0) if r else 0)
            except Exception:
                return True                              # 확인 못 하면 막지 않는다
        return got >= need

    def _vupdate(self, store, v: dict, last: float, now: datetime, session: str, hi: float | None = None, eod: bool = False) -> str | None:
        """현재가(또는 실시간 체결가)로 고점·저점 갱신 → 정리 사유면 닫고 알림. → 사유."""
        if self._paper_alert_limit_active(v):
            return None
        from ..splitguard import jump
        if v.get("last") and jump(v["last"], last):             # 역분할·액면분할 의심 — 손익으로 안 치고 기록에서 뺀다
            with store.db:
                store.db.execute("UPDATE vsignals SET status='EXPIRED', closed=?, exit_reason=? WHERE id=? AND status='OPEN'",
                                 (iso(now), f"분할 의심 제외 ({v['last']:.4g}→{last:.4g})", v["id"]))
            log.warning("가상 포지션 분할 의심 제외 %s %s→%s", v["symbol"], v["last"], last)
            return None
        from ..precursor import vsignal_text
        from ..trading.strategies import SESSION_KO
        why = self._vexit(v, last, max(v["high"] or last, last, hi or 0), now, eod)
        if why and why.startswith(("익절", "손절")) and not self._v_money_ok(store, v["symbol"], now):
            return None                                  # 11/12: 1주·$1 체결로 찍힌 가격은 익절·손절로 안 친다 (CRGO $1 한 건 '익절 +35%')
        hi = max(v["high"] or last, last, hi or 0)
        lo = min(v["low"] or last, last)
        hi_at = iso(now) if hi > (v["high"] or 0) else v.get("high_at")
        with store.db:
            if why:
                cur = store.db.execute("UPDATE vsignals SET status='CLOSED', closed=?, exit_price=?, exit_reason=?, high=?, low=?, last=?, "
                                       "high_at=? WHERE id=? AND status='OPEN'", (iso(now), last, why, hi, lo, last, hi_at, v["id"]))
                if not cur.rowcount:
                    return None                          # 다른 스레드가 먼저 닫음
            else:
                store.db.execute("UPDATE vsignals SET high=?, low=?, last=?, high_at=? WHERE id=?", (hi, lo, last, hi_at, v["id"]))
        if why:
            v.update(status="CLOSED", closed=iso(now), exit_price=last, exit_reason=why, high=hi, low=lo, last=last, high_at=hi_at)
            if not self._paper_alert_limit_active(v) and self.notifier and self._on("vtrade"):
                link = self.link() if self.link else None
                name = (self.universe.get(v["symbol"]) or {}).get("name")
                self.notifier.send(vsignal_text("sell", v["symbol"], name, v, self.cfg, SESSION_KO.get(session, session)),
                                   buttons=[[{"text": "📊 대시보드", "url": f"{link}/?s={v['symbol']}"}]] if link else None)
            log.info("가상 매도 %s %s %+.1f%%", v["symbol"], why, (last / v["entry"] - 1) * 100)
        return why

    # ---------- 공매도·대차 ----------
    def poll_short_daily(self, now: datetime) -> None:
        """최근 평일 5일치 FINRA 공매도·SSR·Reg SHO 파일 중 아직 안 받은 것 (휴장일·미공개 파일은 다음에 다시)."""
        jobs = (("short_volume", self.short.finra, self.store.put_short_volume),
                ("ssr", self.short.ssr, self.store.put_ssr),
                ("reg_sho", self.short.threshold, self.store.put_reg_sho))
        for day in self.short.recent_days(now):
            for kind, fetch, put in jobs:
                key = (kind, day.isoformat())
                if key in self._short_done:
                    continue
                if self.store.query(f"SELECT 1 FROM {kind} WHERE trade_date=? LIMIT 1", key[1:]):
                    self._short_done.add(key)
                    continue
                rows = fetch(day)
                if not rows:
                    continue                       # 아직 안 나왔거나 휴장일
                self._short_done.add(key)
                mine = [r for r in rows if r["symbol"] in self.universe]
                put(mine)
                log.info("%s %s: %d종목 (유니버스)", kind, day, len(mine))

    def poll_borrow(self, now: datetime) -> None:
        _, rows = self.short.borrow()
        ts = iso(now)
        mine = [{"ts": ts, **r} for r in rows if r["symbol"] in self.universe]
        self.store.put_borrow(mine)
        log.debug("대차 %d종목", len(mine))

    def poll_halts(self) -> None:
        rows = [r for r in self.short.halts() if r["symbol"] in self.universe]
        new = [r for r in rows if not self.store.query(
            "SELECT 1 FROM halts WHERE symbol=? AND halt_ts=? AND resume_ts IS ?", (r["symbol"], r["halt_ts"], r["resume_ts"]))]
        if new:
            self.store.put_halts(new)
            for r in new:
                if not r["resume_ts"]:
                    self._event(self.clock(), r["symbol"], "halt", f"⏸ {r['symbol']} 거래정지 ({r['reason_ko']})")
                if self.cfg.halt_alerts and "뉴스" in (r["reason_ko"] or ""):
                    self._halt_alert(r)
            log.info("거래정지 %d건: %s", len(new), ", ".join(f"{r['symbol']}({r['reason_ko']})" for r in new[:10]))

    def _halt_alert(self, r: dict) -> None:
        """뉴스 대기 거래정지 → 바로 알림, 재개 시각이 나오면 한 번 더. 정지된 종목은 실시간 구독에 넣어 재개 순간 거래 터짐을 잡는다.
        10/23: 뉴스 정지 3건 중 BOLT(재개 1분 만에 +57%, 고가 +86%)·AIOK(+267%) 급등, CATX 는 −29% — 방향은 뉴스 내용에 달림."""
        sym = r["symbol"]
        key = (sym, r["halt_ts"], bool(r["resume_ts"]))
        sent = getattr(self, "_halt_sent", set())
        if key in sent:
            return
        sent.add(key)
        self._halt_sent = sent
        self._watch_now([sym])
        f = lambda ts: datetime.fromisoformat(ts).astimezone(ET).strftime("%H:%M") if ts else "?"
        name = (self.universe.get(sym) or {}).get("name") or ""
        last = (self.universe.get(sym) or {}).get("last")
        if r["resume_ts"]:
            text = f"▶ {sym} {name} 거래 재개 예정 {f(r['resume_ts'])} ET (정지 {f(r['halt_ts'])} · {r['reason_ko']})\n재개 순간 거래가 터지면 바로 알림"
        else:
            text = (f"🛑 뉴스 대기 거래정지 ({sym} · {name})\n정지 {f(r['halt_ts'])} ET · 마지막 ${last:.4g}" if last else
                    f"🛑 뉴스 대기 거래정지 ({sym} · {name})\n정지 {f(r['halt_ts'])} ET") + \
                   "\n재개 시각이 나오면 다시 알림 · 실시간 구독에 넣었습니다 (급등일 수도, 악재일 수도)"
        if self.notifier and self._on("halt"):
            self.notifier.send(text)
        log.info("뉴스 정지 알림 %s (%s)", sym, "재개 예정" if r["resume_ts"] else "정지")

    def backfill_details(self, days: int = 14, limit: int = 300) -> None:
        """세부 숫자(가격·주식 수·워런트·Form 4 거래)가 없는 최근 공시를 채운다 (예전에 받은 공시용, 시작할 때 한 번)."""
        if not self.edgar:
            return
        from ..filing_detail import extract, form4
        since = iso(self.clock() - timedelta(days=days))
        rows = self.store.query("SELECT accession, cik, form FROM filings WHERE detail IS NULL AND accepted >= ? "
                                "ORDER BY accepted DESC LIMIT ?", (since, limit))
        done = 0
        for acc, cik, form in rows:
            f = self._lookup(cik, acc)
            if not f:
                continue
            info = {}
            if form == "4":
                xml = self._safe(lambda: self.edgar.form4_xml(cik, f))
                info = form4(xml) if xml else {}
            elif self.dilution:
                info = self.dilution.detail_for(acc)
                if info is None:                       # 예전 캐시(이벤트만) → 지우고 본문을 다시 읽어 세부까지
                    (self.dilution.dir / f"{acc}.json").unlink(missing_ok=True)
                    self._safe(lambda: self.dilution._events_for(cik, f))
                    info = self.dilution.detail_for(acc) or {}
            if not info and f.items:
                info = extract(f.form, f.items, "")
            self.store.db.execute("UPDATE filings SET detail=? WHERE accession=?",
                                  (json.dumps(info, ensure_ascii=False) if info else "{}", acc))
            done += 1
        self.store.db.commit()
        if done:
            log.info("공시 세부 보충 %d건", done)

    def _lookup(self, cik: int, accession: str) -> ed.Filing | None:
        filings = self._safe(lambda: self.edgar.filings(cik)) or []
        return next((f for f in filings if f.accession == accession), None)

    @staticmethod
    def _safe(fn):
        try:
            return fn()
        except Exception as e:
            log.debug("EDGAR 보충 조회 실패: %s", e)
            return None

    def summarize(self, trade_date: str) -> None:
        n = self.store.summarize(trade_date)
        log.info("세션 요약 %s: %d행", trade_date, n)
        self._run("runners", self.record_runners, trade_date)

    def catch_up_summaries(self, days: int = 5) -> None:
        """수집기가 애프터마켓 종료 순간에 꺼져 있었으면 그날 요약·급등주가 빠진다 → 시작할 때 메운다."""
        dates = [d for (d,) in self.store.query(
            "SELECT DISTINCT trade_date FROM prices WHERE session='AFTER' ORDER BY trade_date DESC LIMIT ?", (days,))]
        now = self.clock()
        for d in dates:
            b = self.cal.bounds(datetime.fromisoformat(d).date(), AFTER)
            if b and now < b[1]:
                continue      # 아직 진행 중인 영업일
            if not self.store.query("SELECT 1 FROM session_summary WHERE trade_date=? LIMIT 1", (d,)):
                log.info("빠진 세션 요약 보충: %s", d)
                self.summarize(d)

    def record_runners(self, trade_date: str) -> None:
        """정규장 종가 기준 급등주를 기록하고, 희석 프로필·펌프 신호를 함께 남긴다 (다음 날 결과와 비교용)."""
        r = self.store.query("SELECT MAX(trade_date) FROM prices WHERE trade_date < ? AND session='REGULAR'",
                             (trade_date,))
        prev = r[0][0] if r else None
        if not prev:
            log.warning("급등주 %s: 이전 영업일 데이터가 없어 건너뜀", trade_date)
            return
        day = datetime.fromisoformat(trade_date).date()
        ohlcv = self.store.daily_ohlcv(trade_date)      # 일봉이 있으면 API 를 안 부른다 (종목 수만큼 호출 방지)
        rows = []
        for sym, pc, close in self.store.runner_candidates(trade_date, prev, self.cfg.runner_min_pct):
            row = {"trade_date": trade_date, "symbol": sym, "prev_close": pc, "close": close,
                   "change_pct": (close / pc - 1) * 100, "high": None, "low": None, "volume": None,
                   "close_loc": None, "shares": None, "rotation": None, "dilution_score": None,
                   "dilution_bucket": None, "dilution_reasons": None, "pump_flags": None}
            o = ohlcv.get(sym)
            if o:
                _, h, lo, _, v = o
                row.update(high=h, low=lo, volume=v, close_loc=(close - lo) / (h - lo) if h > lo else None)
            else:
                try:
                    for cd in (self.c.candles(sym, "1d", 3) or {}).get("candles", []):
                        if cd["timestamp"][:10] == trade_date:
                            h, lo, v = float(cd["highPrice"]), float(cd["lowPrice"]), float(cd["volume"])
                            row.update(high=h, low=lo, volume=v,
                                       close_loc=(close - lo) / (h - lo) if h > lo else None)
                except TossApiError as e:
                    log.debug("급등주 일봉 실패 %s: %s", sym, e)
            if self.fund:
                sh = self.fund.shares(sym, day)
                row["shares"] = sh
                if sh and row["volume"]:
                    row["rotation"] = row["volume"] / sh
                prof = self.fund.profile(sym, close, day)
                if prof:
                    row.update(dilution_score=prof.score, dilution_bucket=prof.bucket,
                               dilution_reasons=", ".join(prof.reasons + prof.recent_positive))
                has_cat = bool(self.store.query("SELECT 1 FROM filings WHERE symbol=? AND trade_date=?",
                                                (sym, trade_date)))
                row["pump_flags"] = ", ".join(self.fund.flags(sym, day, has_cat))
                if row["rotation"] is None and row["volume"]:
                    sh2 = row["shares"]
                    if sh2:
                        row["rotation"] = row["volume"] / sh2
            rows.append(row)
        self.store.put_runners(rows)
        log.info("급등주 %s: %d종목 (+%.0f%% 이상)", trade_date, len(rows), self.cfg.runner_min_pct)
