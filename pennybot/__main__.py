"""실행:
  python -m pennybot check                 # 토스 API 연결 점검 (토큰·장 캘린더·시세·세션별 1분봉)
  python -m pennybot accounts              # accountSeq 확인 → .env 의 TOSS_ACCOUNT
  python -m pennybot collect [--once]      # 24시간 세션별 데이터 수집 (state/market.db)
  python -m pennybot summarize --date D    # 영업일 D(미국 날짜)의 세션 요약 다시 만들기
  python -m pennybot trade [--once]        # 세션 매매 엔진 (mode: paper 기본, live 는 이중 확인)
  python -m pennybot dashboard [--demo]    # 로컬 대시보드 http://127.0.0.1:8050 (--demo: 예시 데이터)
  python -m pennybot research [--days 180]  # 과거 데이터로 가설 검증 (데이마켓 재현, 공매도·희석·부양 동기별)
  python -m pennybot signal-audit --days 30  # 신호 감사 (5초 스캔 → 독립 신호, +5%/−5% 선도달)
  python -m pennybot tunnel                # 대시보드 외부 주소 (cloudflared, 주소는 알림으로, 비밀번호 없으면 보기 전용)
  python -m pennybot probe-orders --symbol SYM --yes-real-order   # 토스 정정·취소 동작 실계좌 확인 (1주)
  python -m pennybot vacuum-db              # market.db/trading.db 파일 크기 줄이기 (collect/trade 끈 상태에서)
  python -m pennybot screen                # (구) Coil & Catalyst 스크리닝
  python -m pennybot run [--once]          # (구) 매매 루프
"""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

from .brokers import PaperBroker, TossBroker
from .config import Config, load_config
from .data import YahooFeed
from .engine import Engine
from .toss_api import TossApiError, TossClient, us_price_str


_LS_CLIENT = None


def use_ls() -> bool:
    """LS 키가 있으면 시세는 LS (2026-11-17 토스 계좌를 닫음). PENNYBOT_DATA_SOURCE=toss 로 토스로 되돌릴 수 있다."""
    return bool(os.getenv("LS_APP_KEY") and os.getenv("LS_APP_SECRET")) and os.getenv("PENNYBOT_DATA_SOURCE", "").lower() != "toss"


def make_client(cfg: Config, role: str = "other"):
    global _LS_CLIENT
    if role in ("collector", "trader") and use_ls():
        if _LS_CLIENT is None:
            from .ls_api import LsClient
            _LS_CLIENT = LsClient(os.environ["LS_APP_KEY"], os.environ["LS_APP_SECRET"], cfg.state_dir, cfg.collector.db_path)
        return _LS_CLIENT
    t = cfg.toss
    share = {"collector": t.rate_share_collector, "trader": t.rate_share_trader}.get(role, t.rate_share_other)
    return TossClient(t.client_id, t.client_secret, t.account or None, t.token_path, t.base_url, rate_share=share)


def make_history_client(cfg: Config):
    """과거 데이터 백필(backfill-daily·backfill-minutes)용: LS 에는 과거 봉 조회가 없어 야후 과거 봉을 같은 모양으로 쓴다."""
    if use_ls():
        from .dailysync import YahooHistoryClient
        return YahooHistoryClient()
    return make_client(cfg, "collector")


def _feed(cfg: Config):
    """토스 키가 있으면 토스 시세, 없으면 공개 피드."""
    return TossBroker(make_client(cfg)) if cfg.toss.client_id else YahooFeed()


def _fundamentals(cfg: Config, client):
    """SEC_USER_AGENT 가 있으면 공시 본문 판정(희석 분석)까지, 없으면 None."""
    from .dilution import DilutionService
    from .trading.fundamentals import Fundamentals
    edgar = _edgar(cfg)
    dil = DilutionService(edgar, f"{cfg.state_dir}/edgar_cache") if edgar else None
    return dil, Fundamentals(client, dil)


def setup_file_log(cfg: Config, name: str) -> None:
    """state/logs/<name>.log 에도 남긴다 (창을 닫아도 기록이 남게). 5MB × 5개 순환."""
    from logging.handlers import RotatingFileHandler
    from pathlib import Path
    d = Path(cfg.state_dir) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(d / f"{name}.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(h)


def _edgar(cfg: Config):
    from .screener.edgar import EdgarClient
    if not cfg.sec_user_agent:
        logging.warning("SEC_USER_AGENT 미설정 → 공시 레이어 없이 진행합니다.")
        return None
    return EdgarClient(cfg.sec_user_agent)


def cmd_check(cfg: Config) -> None:
    from .sessions import SessionCalendar
    c = make_client(cfg)
    cal = SessionCalendar(c)
    now = datetime.now(timezone.utc)
    cal.refresh(now)
    print("장 캘린더 (KST):")
    for d in sorted(cal.days):
        for name, (s, e) in cal.days[d].sessions.items():
            print(f"  {d} {name:8s} {s:%m-%d %H:%M} ~ {e:%m-%d %H:%M}")
    print("현재 세션:", cal.classify(now))
    nasdaq = c.stocks_all("NASDAQ")
    print(f"NASDAQ 보통주 {len(nasdaq)}종목")
    sample = [s["symbol"] for s in nasdaq[:5]]
    for p in c.prices(sample):
        print(f"  {p['symbol']:6s} {p['lastPrice']:>10s}  {p.get('timestamp')}")
    if sample:
        sym = "AAPL"
        res = c.candles(sym, "1m", 200)
        ts = [datetime.fromisoformat(x["timestamp"]) - timedelta(seconds=30) for x in res.get("candles", [])]
        print(f"{sym} 최근 1분봉 200개의 세션 분포:", dict(Counter(cal.classify(t)[1] for t in ts)))
        print("  → DAY/PRE/AFTER 가 보이면 1분봉으로 장외 세션 과거치를 받을 수 있습니다.")


def cmd_accounts(cfg: Config) -> None:
    for a in make_client(cfg).accounts():
        print(f"accountSeq={a['accountSeq']}  계좌={a['accountNo']}  유형={a['accountType']}")


def cmd_backfill_daily(cfg: Config, args) -> None:
    """2년치 일봉을 받아 daily_bars 를 채운다 (셋업 백테스트·패턴 학습의 입력)."""
    from .collector import Store
    from .collector.backfill import backfill_daily
    setup_file_log(cfg, "backfill")
    client = make_history_client(cfg)
    store = Store(cfg.collector.db_path)
    syms = [r[0] for r in store.query("SELECT symbol FROM stock_info WHERE symbol IS NOT NULL ORDER BY symbol")]
    if not syms:
        syms = [r[0] for r in store.query("SELECT DISTINCT symbol FROM universe ORDER BY symbol")]
    since = args.since or "2025-01-01"
    log.info("일봉 백필 시작: %d종목, since=%s", len(syms), since)
    rep = backfill_daily(client, store, syms, since=since, sleep=args.pause, limit=args.limit or None,
                         progress=lambda i, n, r: log.info("일봉 진행 %d/%d (누적 %d행)", i, n, r))
    log.info("일봉 백필 끝: %s", rep)


def cmd_daily_sync(cfg: Config, args) -> None:
    """비어 있는 최근 일봉을 야후(정규장 기준)로 채운다 — DB 마지막 일봉 다음 날부터 가장 최근 마감일까지 (--since 로 시작일 지정).
    수집기도 장 마감 뒤 알아서 하지만(LS 어댑터), 며칠 꺼져 있었거나 처음 옮길 때 직접 돌린다."""
    from . import dailysync
    from .collector import Store
    setup_file_log(cfg, "backfill")
    db = cfg.collector.db_path
    target, last = dailysync.needed(db)
    since = args.since or (last or "2025-01-01")
    store = Store(db)
    syms = [r[0] for r in store.query("SELECT DISTINCT symbol FROM universe WHERE snapshot_date=(SELECT MAX(snapshot_date) FROM universe)")]
    log.info("일봉 동기화 시작: %d종목, %s 부터 (목표 %s, DB 마지막 %s)", len(syms), since, target, last)
    rep = dailysync.sync(db, syms, since=since)
    log.info("일봉 동기화 끝: %s", rep)


def cmd_backfill_minutes(cfg: Config, args) -> None:
    from datetime import date, timedelta

    from .collector import Store
    from .collector.backfill import backfill_minutes
    setup_file_log(cfg, "backfill")
    client = make_history_client(cfg)
    store = Store(cfg.collector.db_path)
    syms = [r[0] for r in store.query(
        "SELECT symbol, MAX(ts) AS last FROM prices GROUP BY symbol ORDER BY last DESC")]
    since = args.since or (date.today() - timedelta(days=90)).isoformat()
    log.info("1분봉 백필 시작: %d종목, since=%s, 페이지 %d", len(syms), since, args.pages)
    rep = backfill_minutes(client, store, syms, since=since, pages=args.pages, sleep=args.pause,
                           limit=args.limit or None,
                           progress=lambda i, n, r: log.info("1분봉 진행 %d/%d (누적 %d행)", i, n, r))
    log.info("1분봉 백필 끝: %s", rep)


def cmd_collect(cfg: Config, once: bool) -> None:
    from .collector import Collector, Store
    from .sessions import SessionCalendar
    setup_file_log(cfg, "collect")
    client = make_client(cfg, "collector")
    dil, fund = _fundamentals(cfg, client)
    from .news import NewsClient
    from .shortdata import ShortData
    ua = cfg.sec_user_agent or "pennybot/1.0"
    col = Collector(client, Store(cfg.collector.db_path), SessionCalendar(None if use_ls() else client), cfg.collector,
                    dil.edgar if dil else None, dilution=dil, fundamentals=fund,
                    news=NewsClient(cfg.collector.news_feeds or None, ua),
                    short=ShortData(ua) if cfg.collector.short_data else None,
                    notifier=_notifier(cfg), link=lambda: tunnel_url(cfg), root_cfg=cfg)
    if once:
        col.tick()
    else:
        col.run()


def _notifier(cfg: Config):
    """수집기용 알림 (급등 전조). 텔레그램·웹훅 설정이 없으면 None."""
    from .trading.notify import Notifier
    t = cfg.trading
    return Notifier(t.notify_webhook, t.telegram_token, t.telegram_chat) if (t.notify_webhook or t.telegram_token) else None


def cmd_summarize(cfg: Config, date: str) -> None:
    from .collector import Store
    print(Store(cfg.collector.db_path).summarize(date), "행")


def cmd_audit(cfg: Config, days: int) -> None:
    from .audit import report, text
    print(text(report(cfg.trading.db_path, cfg.collector.db_path, days), days))


def cmd_alert_stats(cfg: Config, days: int) -> None:
    """알림이 난 뒤 실제 성적(종류·세션·등급별)과 모의 체결 비용(세션별)."""
    import sqlite3
    from . import alertperf, tradecost
    db = cfg.collector.db_path
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    mq = lambda sql, a=(): [dict(r) for r in con.execute(sql, a).fetchall()]
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        rs = alertperf.rows(mq, None, since, limit=100000, kinds=alertperf.ALL_KINDS)
    finally:
        pass
    print(alertperf.breakdown_text(alertperf.breakdown(rs), days))
    con.close()
    print()
    print(tradecost.text(tradecost.report(cfg.trading.db_path, db, days), days))


def cmd_rank_train(cfg: Config) -> None:
    """브리핑 순위 모델 지금 다시 학습 (수집기는 새 거래일마다 알아서 한다)."""
    from . import rankmodel
    m = rankmodel.train(cfg.collector.db_path)
    if not m:
        print("학습 못 함 — scikit-learn 미설치(update.bat) 또는 일봉 데이터 부족")
        return
    print(f"학습 끝: {m['since']} ~ {m['through']} · {m['days']}일 · 종목·일 {m['rows']:,} (그날 +30% {m['pos']:,})")
    print(rankmodel.check_text(m) or "지난 모델이 없어 실제 적중률은 다음 학습부터 나옵니다")


def cmd_rule_eval(cfg: Config, rule: str, freeze: str | None, since: str | None, days: int) -> None:
    """알림 규칙 검증 (읽기 전용): 선택 기간 vs 한 번도 안 본 확인 기간, 적중률과 순수익을 같이."""
    from . import ruleeval
    if rule not in ruleeval.RULES:
        raise SystemExit(f"모르는 규칙: {rule} (있는 규칙: {', '.join(ruleeval.RULES)})")
    freeze = freeze or ruleeval.RULE_FROZEN.get(rule, "9999-12-31")
    since = since or (datetime.now(timezone.utc) - timedelta(days=min(days, 120))).date().isoformat()
    print(f"1분봉에서 터짐을 다시 뽑는 중 ({since} 이후, 몇 분 걸림) ...", flush=True)
    events = ruleeval.extract(cfg.collector.db_path, since)
    print(f"터짐 {len(events)}건\n")
    print(ruleeval.text(ruleeval.evaluate(events, rule, freeze), rule, freeze))


def cmd_screen_eval(cfg: Config, freeze: str | None, since: str | None, days: int, session: str | None) -> None:
    """해외 스크리너 식(screens.py) 전부를 과거 터짐 순간에 걸어 비교 (읽기 전용)."""
    from . import screens
    freeze = freeze or "2026-11-04"
    since = since or (datetime.now(timezone.utc) - timedelta(days=min(days, 120))).date().isoformat()
    print(f"1분봉에서 터짐을 다시 뽑고 식 {len(screens.PRESETS)}개를 거는 중 ({since} 이후, 몇 분 걸림) ...", flush=True)
    events = screens.extract(cfg.collector.db_path, since)
    print(f"터짐 {len(events)}건\n")
    for ses in ([session] if session else [None, "DAY", "PRE", "REGULAR", "AFTER"]):
        print(screens.text(screens.evaluate_all(events, freeze, ses), freeze, ses))
        print()


def cmd_overnight(cfg: Config, since: str | None, days: int) -> None:
    """조용한 거래량 폭발 후보와 데이마켓 실제 가격 기준 결과 (읽기 전용)."""
    from . import overnight
    since = since or (datetime.now(timezone.utc) - timedelta(days=min(days, 400))).date().isoformat()
    print(overnight.text(overnight.evaluate(cfg.collector.db_path, since)))


def cmd_halt_resume(cfg: Config, since: str | None) -> None:
    """급락 중 거래정지 → 재개 직후 매수했다면 (재개 첫 가격 vs 1분 뒤, 읽기 전용)."""
    from . import haltresume
    print(haltresume.text(haltresume.events(cfg.collector.db_path, since)))


def cmd_signal_audit(cfg: Config, days: int, gap: int, horizon: int) -> None:
    from .signalaudit import report, save, text
    rep = report(cfg.trading.db_path, cfg.collector.db_path, days, gap, horizon)
    print(text(rep, days))
    if not rep.get("error"):
        print(f"\n저장: {save(rep, cfg.state_dir)}")


def cmd_vacuum_db(cfg: Config) -> None:
    """DELETE 만으로는 빈 페이지가 재사용될 뿐 파일이 작아지지 않는다. collect/trade 를 끈 상태에서
    실행할 것 (파일을 통째로 다시 쓰므로 그동안 다른 프로세스의 쓰기를 막는다)."""
    import sqlite3
    for name, path in (("market.db", cfg.collector.db_path), ("trading.db", cfg.trading.db_path)):
        if not Path(path).exists():
            continue
        before = Path(path).stat().st_size
        con = sqlite3.connect(path)
        con.execute("VACUUM")
        con.close()
        after = Path(path).stat().st_size
        print(f"{name}: {before / 1e6:.0f}MB -> {after / 1e6:.0f}MB")


def cmd_trade(cfg: Config, once: bool) -> None:
    from pathlib import Path

    from .sessions import SessionCalendar
    from .trading import Control, Journal, LiveExchange, PaperExchange, TossMarket, Trader
    from .trading.market import MarketView
    from .trading import messages as msg
    from .trading.notify import Notifier, TelegramCommands

    setup_file_log(cfg, "trade")
    client = make_client(cfg, "trader")
    t = cfg.trading
    if cfg.is_live:
        try:
            rate = client.commission_rate("US")
            if rate is not None:
                t.fee_pct = rate * 100
                logging.info("토스 미국 주식 수수료 %.3f%%", t.fee_pct)
        except Exception as e:
            logging.warning("수수료 조회 실패 → 설정값 %.3f%% 사용 (%s)", t.fee_pct, e)
    market, stream = TossMarket(client), None
    if t.use_stream:
        from . import stream as ws
        if ws.available():
            # 계정당 웹소켓 2개까지 → 매매 봇만 1개. 모의 모드는 시세만 (모의 주문은 토스에 없으므로)
            mk = getattr(client, "make_stream", None)         # 11/17: LS 클라이언트면 LS 웹소켓 (호가·체결)
            stream = (mk(daily=False, name="ls-trade").start() if mk else
                      ws.TossStream(client, cfg.toss.account if cfg.is_live else None).start())
            market = ws.StreamMarket(stream, market, t.stream_max_age_seconds)
        else:
            logging.warning("websocket-client 미설치 → REST 폴링만 사용 (pip install websocket-client)")
    if cfg.is_live:
        ex = LiveExchange(client, market)
        logging.warning("⚠️  실거래 모드: 토스증권 계좌로 실제 주문이 나갑니다.")
    else:
        from .splitguard import GuardedMarket              # 역분할·액면분할로 가격이 튀어도 모의 손익이 안 망가지게
        ex = PaperExchange(GuardedMarket(market, Path(cfg.state_dir) / "split_factors.json"), t.paper_cash,
                           Path(cfg.state_dir) / "paper_account.json", fee_pct=t.fee_pct)
    cal = SessionCalendar(None if use_ls() else client)      # LS 에는 장 캘린더가 없어 평일 근사(static_day)
    if not Path(cfg.collector.db_path).exists():
        logging.warning("수집기 DB(%s)가 없습니다. 'python -m pennybot collect' 를 같이 돌려야 전략이 후보를 찾습니다.",
                        cfg.collector.db_path)
        from .collector import Store
        Store(cfg.collector.db_path)
    _, fund = _fundamentals(cfg, client)
    notifier = Notifier(t.notify_webhook, t.telegram_token, t.telegram_chat)
    control = Control(cfg.state_dir)
    trader = Trader(ex, Journal(t.db_path, mode=cfg.mode), cal,
                    MarketView(cfg.collector.db_path, client, cal, ex), t, control,
                    notifier, fund=fund, stream=stream, reports_dir=str(Path(cfg.state_dir) / "reports"),
                    link=lambda: tunnel_url(cfg))
    if t.telegram_token and t.telegram_chat and not once:
        TelegramCommands(t.telegram_token, t.telegram_chat, control, trader, notifier,
                         market_db=cfg.collector.db_path).start()
        notifier.send(msg.started(cfg.mode, tunnel_url(cfg)))
    if once:
        trader.tick()
    else:
        trader.run()


def cmd_probe_orders(cfg: Config, symbol: str, confirmed: bool) -> None:
    """토스의 정정·취소 동작을 실계좌로 한 번 확인한다.
    시장가의 절반 가격에 1주 지정가 매수(체결되지 않을 가격) → 가격 정정 → 취소, 각 id 의 상태를 기록."""
    import json
    import time as _t
    from pathlib import Path
    if not confirmed:
        raise SystemExit("실제 주문이 나갑니다 (1주, 체결되지 않을 가격, 곧바로 취소). "
                         "확인했다면 --yes-real-order 를 붙여 다시 실행하세요.")
    c = make_client(cfg)
    ob = c.orderbook(symbol)
    bids = ob.get("bids") or []
    if not bids:
        raise SystemExit(f"{symbol} 호가가 없습니다. 장이 열린 시간(데이·프리·정규)에 유동성 있는 종목으로 하세요.")
    bid = float(bids[0]["price"])
    log = []

    def snap(label, ids):
        for i in ids:
            try:
                d = c.get_order(i)
                log.append({"step": label, "id": i, "status": d["status"],
                            "filled": d["execution"]["filledQuantity"], "price": d.get("price")})
            except Exception as e:
                log.append({"step": label, "id": i, "error": str(e)})
        print(json.dumps(log[-len(ids):], ensure_ascii=False))

    o1 = c.create_order({"symbol": symbol, "side": "BUY", "orderType": "LIMIT", "quantity": "1",
                         "price": us_price_str(max(bid * 0.5, 0.01)), "timeInForce": "DAY"})["orderId"]
    _t.sleep(2); snap("주문", [o1])
    o2 = c.modify_order(o1, max(bid * 0.55, 0.01))["orderId"]
    _t.sleep(3); snap("정정 후", [o1, o2])
    o3 = (c.cancel_order(o2) or {}).get("orderId")
    for k in range(5):
        _t.sleep(2); snap(f"취소 후 {2 * (k + 1)}초", [x for x in (o1, o2, o3) if x])
    open_ids = {o["orderId"] for o in (c.list_orders("OPEN") or {}).get("orders", [])}
    log.append({"step": "미체결 목록", "open": sorted(open_ids & {o1, o2, o3} - {None})})
    out = Path(cfg.state_dir) / "probe_orders.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n결과 저장: {out} — 정정 후 원주문이 REPLACED 인지, 취소 후 어느 id 가 CANCELED 가 되는지 확인하세요.")


def cmd_dashboard(cfg: Config, port: int, demo: bool) -> None:
    from .dashboard import serve
    if demo:
        from .dashboard.demo import build
        cfg.trading.db_path, cfg.collector.db_path = build("state_demo")
        cfg.state_dir = "state_demo"
        print("⚠️  예시 데이터(state_demo/)로 띄웁니다. 실제 계좌·시장 데이터가 아닙니다.")
    serve(cfg, port)


def cmd_tunnel(cfg: Config, port: int) -> None:
    """대시보드를 외부 주소(https://….trycloudflare.com)로 연다. 주소는 켤 때마다 바뀌므로 알림으로 보낸다."""
    import re
    import shutil
    import subprocess
    from pathlib import Path

    from .trading.notify import Notifier
    # 비밀번호가 없으면 외부 주소는 보기 전용 (대시보드가 외부에서 온 제어 요청을 거절)
    how = ("아이디 아무거나, 비밀번호는 .env 의 PENNYBOT_DASHBOARD_PASSWORD" if cfg.dashboard_password
           else "비밀번호 없음 · 보기 전용, 조작은 이 컴퓨터나 텔레그램으로")
    # 11/17: 다른 프로그램(AXIS start_dashboard.py)이 시작할 때 'cloudflared.exe' 를 전부 종료해서 우리 터널이 코드 15 로 같이 죽었음
    #        → 같은 파일을 다른 이름(pbtunnel.exe)으로 복사해서 쓴다 (프로세스 이름이 달라 그 종료에 안 걸림)
    own, src = Path("tools/pbtunnel.exe"), Path("tools/cloudflared.exe")
    if not own.exists() and src.exists():
        shutil.copy2(src, own)
    exe = next((p for p in (own, src, Path("tools/cloudflared")) if p.exists()), None) \
        or shutil.which("cloudflared")
    if not exe:
        raise SystemExit("cloudflared 가 없습니다. tunnel.bat 이 받아 오거나,"
                         " https://github.com/cloudflare/cloudflared/releases 에서 tools 폴더에 넣으세요.")
    t = cfg.trading
    setup_file_log(cfg, "tunnel")                         # 11/16: 터널이 왜 끊기는지 남기려고 파일 로그 (state/logs/tunnel.log)
    notifier = Notifier(t.notify_webhook, t.telegram_token, t.telegram_chat, background=False)
    url_file = Path(cfg.state_dir) / "tunnel_url.txt"     # 매매 봇이 알림·/대시보드 에 붙인다
    url_file.unlink(missing_ok=True)
    p = subprocess.Popen([str(exe), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
    sent = False
    try:
        for line in p.stderr:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and not sent:
                sent = True
                url_file.parent.mkdir(parents=True, exist_ok=True)
                url_file.write_text(m.group(0), encoding="utf-8")
                print(f"외부 주소: {m.group(0)}  ({how})")
                notifier.send(f"🌐 대시보드 외부 주소\n{m.group(0)}\n{how}")
            elif any(w in line for w in (" ERR ", " WRN ", "Unregistered", "Retrying", "connection", "Connection")):
                logging.warning("cloudflared: %s", line.strip()[:300])
    finally:
        url_file.unlink(missing_ok=True)
    code = p.wait()
    logging.warning("cloudflared 종료 (코드 %s) — 자동 재시작되면 외부 주소가 바뀝니다", code)
    raise SystemExit(f"cloudflared 종료 (코드 {code})")


def tunnel_url(cfg: Config) -> str | None:
    """tunnel 이 켜져 있으면 대시보드 외부 주소."""
    from pathlib import Path
    try:
        return Path(cfg.state_dir, "tunnel_url.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def cmd_research(cfg: Config, args) -> None:
    """과거 데이터로 가설 검증 (토스 일봉·1분봉 + FINRA 공매도 + SEC 공시). 처음은 오래 걸리고, 받은 자료는 캐시."""
    from .research import format_report, run
    setup_file_log(cfg, "research")
    print(format_report(run(cfg, days=args.days, edgar=not args.no_edgar, min_pct=args.min_pct)))


def cmd_bigruns(cfg: Config, args) -> None:
    """대박 급등(+500%) 사례의 급등 전 차트·데이마켓 분석 vs 비교군. 먼저 research 로 일봉을 받아 둬야 한다."""
    from .bigruns import format_report, run
    setup_file_log(cfg, "research")
    print(format_report(run(cfg, with_intraday=not args.no_intraday)))


def cmd_chart30(cfg: Config) -> None:
    """급등 전 30일 일봉 차트 조건 찾기 (전 종목·전 기간, 학습/검증 분리). research 로 일봉을 받아 둬야 한다."""
    from .chart30 import format_report, run
    setup_file_log(cfg, "research")
    print(format_report(run(cfg)))


def cmd_trigger(cfg: Config) -> None:
    """감시 목록 + 데이마켓·프리마켓 매수 신호 과거 재현 (1분봉 받는 데 시간 걸림, 받은 건 캐시)."""
    from .trigger import format_report, run
    setup_file_log(cfg, "research")
    print(format_report(run(cfg)))


def cmd_anatomy(cfg: Config) -> None:
    """장중 +20% 이상 찍은 날 전체의 1분봉 해부 (결과로 고르지 않음): 하루 흐름·개미털기·VWAP·다음 날·진입/청산 규칙."""
    from .anatomy import format_report, run
    setup_file_log(cfg, "research")
    print(format_report(run(cfg)))


def cmd_backtest(cfg: Config, args) -> None:
    """수집기 DB 를 재생해 매매 엔진을 그대로 돌린다 (토스 API 접속 없음)."""
    from datetime import date, datetime
    from pathlib import Path

    from .backtest import Backtest, ReplayClient, apply_params, format_report, replay_calendar, _DB

    db = cfg.collector.db_path
    if not Path(db).exists():
        raise SystemExit(f"수집기 DB({db})가 없습니다. 먼저 'python -m pennybot collect' 로 데이터를 모으세요.")
    rng = _DB(db).q("SELECT MIN(trade_date), MAX(trade_date) FROM prices")
    if not rng or not rng[0][0]:
        raise SystemExit("수집기 DB 에 가격 기록이 없습니다.")
    start = date.fromisoformat(args.start or rng[0][0])
    end = date.fromisoformat(args.end or rng[0][1])
    params = apply_params(cfg.trading, args.param)
    fund = None
    if args.with_edgar:
        # 희석 프로필은 날짜 기준으로 잘리므로(제출일 ≤ 재생일) 그대로 써도 미래 데이터가 섞이지 않는다
        from .dilution import DilutionService
        from .trading.fundamentals import Fundamentals
        edgar = _edgar(cfg)
        if edgar:   # 발행주식 수는 재생 시점 값이 없어 쓰지 않는다 (ReplayClient.stocks → 빈 값)
            fund = Fundamentals(ReplayClient(db, replay_calendar(_DB(db), start, end), datetime.now),
                                DilutionService(edgar, f"{cfg.state_dir}/edgar_cache"), lag_days=1)
    out = Path(args.out or f"{cfg.state_dir}/backtests/{datetime.now():%Y%m%d-%H%M%S}")
    rep = Backtest(db, cfg.trading, start, end, out, step_seconds=args.step, fee_pct=args.fee,
                   half_spread_pct=args.half_spread, train_frac=args.train_frac, fund=fund, params=params).run()
    print(format_report(rep))
    print(f"\n결과: {out}/report.json, 매매 기록: {out}/backtest.db (대시보드 '백테스트' 탭)")


def cmd_telegram_setup(cfg: Config) -> None:
    """텔레그램 chat id 찾기: 봇에게 아무 메시지나 보낸 뒤 실행."""
    import requests
    tok = cfg.trading.telegram_token
    if not tok:
        raise SystemExit("먼저 .env 에 PENNYBOT_TELEGRAM_TOKEN 을 넣으세요 (텔레그램 @BotFather → /newbot 으로 발급).")
    try:
        r = requests.get(f"https://api.telegram.org/bot{tok}/getUpdates", timeout=15).json()
    except requests.RequestException as e:
        raise SystemExit("텔레그램 접속 실패: " + str(e).replace(tok, "***"))
    if r.get("error_code") == 409:
        raise SystemExit("매매 봇이 이미 텔레그램 명령을 받고 있습니다. 매매 창을 잠시 닫고 다시 실행하세요.")
    if not r.get("ok"):
        raise SystemExit(f"토큰이 맞지 않습니다: {r.get('description')}")
    chats = {(u.get("message") or {}).get("chat", {}).get("id"): (u.get("message") or {}).get("chat", {})
             for u in r.get("result", []) if u.get("message")}
    if not chats:
        raise SystemExit("받은 메시지가 없습니다. 텔레그램에서 내 봇을 찾아 아무 말이나 보낸 뒤 다시 실행하세요.")
    for cid, c in chats.items():
        print(f"chat id: {cid}  ({c.get('first_name') or c.get('title') or ''})")
    print("\n.env 에  PENNYBOT_TELEGRAM_CHAT=<위 숫자>  를 넣으면 알림·원격 제어가 켜집니다.")


def cmd_screen(cfg: Config) -> None:
    from .screener import run_screen
    picks = run_screen(cfg.screener, _feed(cfg), _edgar(cfg), cfg.state_dir)
    print(f"\n{'순위':>4} {'종목':<6} {'총점':>6} {'응축':>6} {'공시':>6} {'현재가':>8} {'피벗':>8}  사유")
    for i, p in enumerate(picks, 1):
        print(f"{i:>4} {p.symbol:<6} {p.score:>6.1f} {p.coil:>6.1f} {p.catalyst:>+6.1f} "
              f"{p.price:>8.4f} {p.pivot:>8.4f}  {', '.join(p.reasons)}")


def cmd_run(cfg: Config, once: bool) -> None:
    if cfg.is_live:
        broker = TossBroker(make_client(cfg))
        logging.warning("⚠️  실거래 모드: 토스증권 계좌로 실제 주문이 나갑니다.")
    else:
        broker = PaperBroker(_feed(cfg), cash=cfg.paper_cash)
    engine = Engine(cfg, broker)
    if once:
        engine.tick()
    else:
        engine.run()


LOCK_COMMANDS = {"collect", "trade", "dashboard"}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


_LAUNCHER_EXES = {"python.exe", "pythonw.exe", "py.exe", "pyw.exe",
                  "cmd.exe", "powershell.exe", "pwsh.exe"}
_SHELL_EXES = {"cmd.exe", "powershell.exe", "pwsh.exe"}


def _win_process_table() -> dict:
    """윈도우 프로세스 표 {pid: {ppid, name, cmd}}. 실패하면 빈 dict."""
    import json
    import subprocess
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "Get-CimInstance Win32_Process | ForEach-Object { "
          "[pscustomobject]@{pid=$_.ProcessId; ppid=$_.ParentProcessId; "
          "name=$_.Name; cmd=$_.CommandLine} } | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=25, encoding="utf-8", errors="replace")
        data = json.loads(r.stdout.strip() or "[]")
    except Exception:
        return {}
    if isinstance(data, dict):
        data = [data]
    out = {}
    for d in data:
        try:
            out[int(d["pid"])] = {"ppid": int(d.get("ppid") or 0),
                                  "name": (d.get("name") or "").lower(),
                                  "cmd": d.get("cmd") or ""}
        except (TypeError, ValueError, KeyError):
            continue
    return out


def _ancestor_pids(pid: int, table: dict) -> set:
    """pid 의 조상 PID 집합 (자기 자신 제외). 이 집합은 절대 죽이면 안 된다."""
    out, cur, guard = set(), pid, 0
    while guard < 64:
        rec = table.get(cur)
        if not rec:
            break
        parent = rec["ppid"]
        if not parent or parent in out:
            break
        out.add(parent)
        cur, guard = parent, guard + 1
    return out


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    import time
    end = time.time() + timeout
    while time.time() < end:
        if not _pid_alive(pid):
            return True
        time.sleep(0.2)
    return not _pid_alive(pid)


def _old_tree_root(pid: int, command: str, table: dict, mine: set) -> int:
    """옛 인스턴스를 확실히 끝낼 PID(보통 그 run_forever.bat 의 cmd.exe). 0 이면 손대지 않음."""
    rec = table.get(pid)
    if rec and rec["cmd"] and command not in rec["cmd"]:
        return 0                                       # PID 재사용 — 다른 명령이므로 건드리지 않음
    root, cur, seen = pid, pid, set()
    while True:                                        # 옛 트리의 루트(cmd.exe)를 찾아 올라간다
        r = table.get(cur)
        if not r:
            break
        parent = r["ppid"]
        if not parent or parent in seen or parent in mine:
            break
        prec = table.get(parent)
        if not prec or prec["name"] not in _LAUNCHER_EXES:
            break                                      # explorer.exe 등 바깥 프로세스는 넘어가지 않음
        seen.add(parent)
        if prec["name"] in _SHELL_EXES:
            root = parent
        cur = parent
    if root == os.getpid() or root in mine:
        return 0
    return root


def _stop_other_instance(pid: int, command: str) -> bool:
    """옛 인스턴스(pid)를 종료한다. 성공(그리고 실제로 죽었으면) True.

    run_forever.bat 은 프로그램이 죽으면 30초 뒤 다시 켜므로, python 프로세스만 죽이면
    옛 창이 되살아나 중복이 된다. 그래서 옛 프로세스의 **실행 루트(그 cmd 창)만** 골라
    `/T` 로 정리한다. 단 내 조상 계보(= 이 새 창)는 절대 건드리지 않는다.
    """
    if pid <= 0 or pid == os.getpid():
        return False
    if sys.platform != "win32":
        import signal
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False
        return _wait_dead(pid)

    import subprocess
    table = _win_process_table()
    mine = _ancestor_pids(os.getpid(), table)          # 이 프로세스의 계보 = 손대면 자살
    root = _old_tree_root(pid, command, table, mine)
    if not root:
        return False
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(root)],
                       capture_output=True, timeout=20)
    except Exception:
        return False
    return _wait_dead(pid)


def _single_instance(cfg: Config, command: str):
    if command not in LOCK_COMMANDS:
        return None
    path = Path(cfg.state_dir) / f"{command}.pid"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = 0
    if pid and pid != os.getpid() and _pid_alive(pid):
        if _stop_other_instance(pid, command):
            print(f"[{command}] 켜져 있던 옛 프로세스(PID {pid})를 종료하고 새로 시작합니다.")
        else:
            print(f"[{command}] 이미 실행 중입니다 (PID {pid}) - 종료하지 못해 이 창을 닫습니다."
                  f" 직접 끄려면: taskkill /F /T /PID {pid}")
            raise SystemExit(3)
    path.write_text(str(os.getpid()), encoding="utf-8")
    return path


def _release_lock(path) -> None:
    if not path:
        return
    try:
        if path.read_text(encoding="utf-8").strip() == str(os.getpid()):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="미국 페니주 자동매매 (토스증권)")
    ap.add_argument("command", nargs="?", default="collect",
                    choices=["check", "accounts", "collect", "summarize", "audit", "signal-audit", "alert-stats", "trade", "dashboard",
                             "probe-orders", "backtest", "research", "bigruns", "chart30", "trigger", "anatomy",
                             "telegram-setup", "tunnel", "screen", "run", "backfill-daily", "backfill-minutes", "daily-sync",
                             "vacuum-db", "rule-eval", "screen-eval", "overnight", "halt-resume", "rank-train"])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--rule", default="session-score", help="rule-eval: 검증할 규칙 이름 (ruleeval.RULES)")
    ap.add_argument("--freeze", help="rule-eval: 이 날(YYYY-MM-DD) 이후를 '한 번도 안 본 확인 기간'으로 (기본: 규칙별 고정일)")
    ap.add_argument("--session", choices=["DAY", "PRE", "REGULAR", "AFTER"], help="screen-eval: 이 세션만 (기본: 전체 + 세션별)")
    ap.add_argument("--once", action="store_true", help="collect/run: 한 번만 실행")
    ap.add_argument("--date", help="summarize: 미국 영업일 YYYY-MM-DD")
    ap.add_argument("--port", type=int, default=8050, help="dashboard 포트")
    ap.add_argument("--demo", action="store_true", help="dashboard: 예시 데이터로 미리보기")
    ap.add_argument("--symbol", help="probe-orders: 확인에 쓸 종목 (유동성 있는 종목)")
    ap.add_argument("--yes-real-order", action="store_true", help="probe-orders: 실제 주문 확인")
    ap.add_argument("--start", help="backtest: 시작 영업일 (기본: DB 첫날)")
    ap.add_argument("--end", help="backtest: 끝 영업일 (기본: DB 마지막 날)")
    ap.add_argument("--step", type=int, default=60, help="backtest: 재생 간격(초)")
    ap.add_argument("--fee", type=float, default=0.1, help="backtest: 수수료 %%")
    ap.add_argument("--half-spread", type=float, default=0.75, help="backtest: 호가 기록 없을 때 가정 반스프레드 %%")
    ap.add_argument("--train-frac", type=float, default=0.7, help="backtest: 학습 구간 비율")
    ap.add_argument("--param", action="append", help="backtest: 설정 덮어쓰기 (예: runner_overnight.trail_pct=6)")
    ap.add_argument("--with-edgar", action="store_true", help="backtest: SEC 희석 프로필 사용 (네트워크 필요)")
    ap.add_argument("--out", help="backtest: 결과 폴더")
    ap.add_argument("--days", type=int, default=180, help="research/signal-audit/audit: 최근 며칠")
    ap.add_argument("--gap-minutes", type=int, default=30, help="signal-audit: 같은 종목 신호를 새로 볼 간격(분)")
    ap.add_argument("--horizon", type=int, default=60, help="signal-audit: 신호 후 몇 분까지 볼지")
    ap.add_argument("--no-edgar", action="store_true", help="research: SEC 공시 판정 생략 (빠름)")
    ap.add_argument("--no-intraday", action="store_true", help="bigruns: 1분봉(데이마켓) 분석 생략 (빠름)")
    ap.add_argument("--min-pct", type=float, default=30.0, help="research: 급등 기준 %%")
    ap.add_argument("--since", help="backfill-daily: 언제까지 거슬러 받을지 (기본 2025-01-01) / "
                                    "backfill-minutes: 기본 90일 전")
    ap.add_argument("--limit", type=int, default=0, help="backfill: 종목 수 제한 (0 = 전체)")
    ap.add_argument("--pause", type=float, default=0.1, help="backfill: 종목당 대기(초)")
    ap.add_argument("--pages", type=int, default=20, help="backfill-minutes: 종목당 최대 페이지 (200봉/페이지)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):    # 윈도우 콘솔(cp949)에서 이모지 때문에 멈추지 않게
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cfg = load_config(args.config)
    lock = _single_instance(cfg, args.command)
    if lock:
        import atexit
        atexit.register(_release_lock, lock)
    try:
        _dispatch(cfg, args)
    except KeyboardInterrupt:
        print("\n중지했습니다.")
    except TossApiError as e:
        raise SystemExit(f"토스 API 오류: {e}\n" + _HINT.get(e.status, ""))
    except ValueError as e:
        if "TOSS_" not in str(e):
            raise
        raise SystemExit(f"{e}\n.env 파일에 토스 Open API 키를 넣으세요 (README '내 컴퓨터에서 실행하기').")
    except Exception as e:
        import requests
        if isinstance(e, requests.ConnectionError):
            raise SystemExit(f"인터넷 연결 오류: {e}")
        raise


_HINT = {
    401: "키(TOSS_CLIENT_ID/SECRET)가 틀렸거나 만료됐습니다. .env 를 확인하세요.",
    403: "허용 IP 에 이 컴퓨터의 공인 IP 가 등록돼 있지 않습니다. 토스증권 설정 > Open API > 허용 IP 관리에서 등록하세요."
         " (집 인터넷 IP 는 가끔 바뀝니다)",
}


def _dispatch(cfg, args) -> None:
    {
        "check": lambda: cmd_check(cfg),
        "accounts": lambda: cmd_accounts(cfg),
        "collect": lambda: cmd_collect(cfg, args.once),
        "summarize": lambda: cmd_summarize(cfg, args.date),
        "audit": lambda: cmd_audit(cfg, args.days),
        "signal-audit": lambda: cmd_signal_audit(cfg, args.days, args.gap_minutes, args.horizon),
        "alert-stats": lambda: cmd_alert_stats(cfg, args.days),
        "rank-train": lambda: cmd_rank_train(cfg),
        "rule-eval": lambda: cmd_rule_eval(cfg, args.rule, args.freeze, args.since, args.days),
        "screen-eval": lambda: cmd_screen_eval(cfg, args.freeze, args.since, args.days, args.session),
        "overnight": lambda: cmd_overnight(cfg, args.since, args.days),
        "halt-resume": lambda: cmd_halt_resume(cfg, args.since),
        "trade": lambda: cmd_trade(cfg, args.once),
        "dashboard": lambda: cmd_dashboard(cfg, args.port, args.demo),
        "probe-orders": lambda: cmd_probe_orders(cfg, args.symbol, args.yes_real_order),
        "backtest": lambda: cmd_backtest(cfg, args),
        "telegram-setup": lambda: cmd_telegram_setup(cfg),
        "tunnel": lambda: cmd_tunnel(cfg, args.port),
        "research": lambda: cmd_research(cfg, args),
        "bigruns": lambda: cmd_bigruns(cfg, args),
        "chart30": lambda: cmd_chart30(cfg),
        "trigger": lambda: cmd_trigger(cfg),
        "anatomy": lambda: cmd_anatomy(cfg),
        "screen": lambda: cmd_screen(cfg),
        "run": lambda: cmd_run(cfg, args.once),
        "backfill-daily": lambda: cmd_backfill_daily(cfg, args),
        "backfill-minutes": lambda: cmd_backfill_minutes(cfg, args),
        "daily-sync": lambda: cmd_daily_sync(cfg, args),
        "vacuum-db": lambda: cmd_vacuum_db(cfg),
    }[args.command]()


if __name__ == "__main__":
    main()
