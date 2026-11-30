"""설정 로딩: config.yaml + 환경변수(.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml
from dotenv import load_dotenv


@dataclass
class StrategyConfig:
    min_price: float = 0.50          # 너무 싼 종목(서브페니) 제외
    max_price: float = 5.00          # 페니주 상한
    min_gap_pct: float = 10.0        # 전일 대비 최소 상승률
    min_day_volume: float = 1_000_000
    min_dollar_volume: float = 1_000_000
    max_spread_pct: float = 2.0      # 호가 스프레드 상한
    opening_range_minutes: int = 15  # 개장 후 고가 돌파 기준 구간
    rvol_lookback_bars: int = 20
    min_bar_rvol: float = 2.0        # 직전 봉 거래량 / 평균
    stop_loss_pct: float = 5.0
    take_profit_pct: float = 12.0
    trailing_stop_pct: float = 4.0
    max_hold_minutes: int = 120
    min_volume_pace: float = 2.0     # 피벗 돌파: 당일 거래량이 평소 페이스의 N배
    pivot_stop_buffer_pct: float = 3.0   # 피벗 아래 3% 이탈 시 손절 (돌파 실패)
    no_new_entries_after: str = "15:00"   # 미 동부시간
    flatten_at: str = "15:50"             # 장 마감 전 전량 청산


@dataclass
class RiskConfig:
    max_position_usd: float = 200.0
    max_open_positions: int = 3
    max_daily_loss_usd: float = 100.0
    max_trades_per_day: int = 10
    entry_slippage_pct: float = 0.5   # 지정가 = ask * (1 + x%)
    exit_slippage_pct: float = 1.0    # 지정가 = bid * (1 - x%)


@dataclass
class ScreenerConfig:
    universe_file: str = ""          # 비우면 SEC 상장종목 전체 (OTC 제외)
    min_price: float = 0.50
    max_price: float = 5.00
    min_dollar_vol_20: float = 300_000   # 터지기 전이라 장중 기준보다 낮게
    max_ret_5: float = 0.50              # 5일 +50% 넘으면 이미 군중 진입
    min_ret_120: float = -0.85           # 6개월 -85% 이하 = 상습 희석 의심
    min_dist_to_pivot: float = -0.02     # 피벗 -2% ~ +15% 아래
    max_dist_to_pivot: float = 0.15
    catalyst_top_k: int = 60             # 공시 조회할 상위 후보 수
    top_n: int = 15                      # 최종 감시종목 수
    workers: int = 4
    weights: dict = field(default_factory=dict)   # scorer.DEFAULT_WEIGHTS 덮어쓰기
    catalyst: dict = field(default_factory=dict)  # edgar.evaluate 기간 설정 덮어쓰기

    def filter_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "min_price", "max_price", "min_dollar_vol_20", "max_ret_5", "min_ret_120",
            "min_dist_to_pivot", "max_dist_to_pivot")}


@dataclass
class TossConfig:
    base_url: str = "https://openapi.tossinvest.com"
    token_path: str = "state/toss_token.json"   # 프로세스 간 토큰 공유 (client 당 유효 토큰 1개)
    client_id: str = ""
    client_secret: str = ""
    account: str = ""                           # accountSeq (GET /api/v1/accounts)
    # 그룹별 초당 한도를 프로세스끼리 나눠 쓴다 (합이 1 이하). 둘 다 90%를 쓰면 합쳐서 한도 초과
    rate_share_collector: float = 0.55
    rate_share_trader: float = 0.35
    rate_share_other: float = 0.1


@dataclass
class CollectorConfig:
    db_path: str = "state/market.db"
    markets: list = field(default_factory=lambda: ["NASDAQ", "NYSE", "AMEX"])
    min_price: float = 0.01          # 수집은 매매 범위보다 넓게 (11/06: 서브페니도 감시, RCT·SHFS 놓침)
    max_price: float = 20.0          # 11/07: 10→20 (AIOK $13 +123% 놓침)
    price_poll_seconds: int = 60     # 유니버스 전체 현재가 (200개씩 묶음 조회)
    stall_restart_minutes: int = 15  # 메인 루프가 이만큼 통째로 멈추면 프로세스 재시작 (run_forever 가 다시 켬). 0 = 끔
    watch_size: int = 120            # 호가·1분봉을 촘촘히 받을 종목 수
    watch_rank_slots: int = 50       # 최신 랭킹에서 거래대금·거래량·회전율 상위로 채울 칸
    watch_flow_slots: int = 25       # 최근 터짐·수급·신선한 공시·승격 종목 칸
    watch_rotation_slots: int = 45   # 최근에 안 본 유니버스 종목을 돌려 볼 칸
    watch_rotation_minutes: int = 10 # 순환 묶음을 바꾸는 주기
    watch_filing_minutes: int = 60   # 공시는 이 시간 안에서만 새 수급으로 우선
    watch_flow_minutes: int = 30     # 이 시간 안의 터짐·수급 이벤트를 새 수급으로
    watch_promote_minutes: int = 30  # 급증 종목을 감시 목록에 유지하는 시간
    orderbook_poll_seconds: int = 60
    candle_sync_minutes: int = 30    # 감시 종목 1분봉 동기화 주기 (세션 종료 시에도 실행)
    ranking_poll_minutes: int = 10   # 휴장·애프터마켓
    ranking_poll_live_seconds: int = 60   # 데이·프리·정규장: 랭킹이 계속 바뀌므로 1분마다
    edgar_poll_minutes: int = 1
    runner_min_pct: float = 30.0     # 정규장 종가 기준 이만큼 오른 종목을 급등주로 기록
    news_poll_minutes: int = 2
    precursor: bool = True           # 급등 전조 점수 (일봉: 장 마감 후 전 종목, 장중: 점수 높은 종목 1분마다)
    precursor_min_score: int = 5     # 장중 감시·알림 대상 일봉 점수 (최대 10)
    precursor_live_max: int = 200    # 장중 감시 종목 수 상한 (11/07: 80→200, 체결 없는 종목은 1분봉을 다시 안 받아 조회 수는 그대로)
    precursor_rank_max: int = 40     # 목록 밖이라도 지금 랭킹(급등률·거래대금·거래량)에 든 종목을 이만큼 더 장중 감시
    tv_scan_seconds: float = 10.0    # 트레이딩뷰 스크리너(.env TV_SESSIONID·TV_SESSIONID_SIGN)로 전 종목 1분·5분봉 거래대금 (0 = 끔)
    trigger_log: bool = True                # 트리거 순간 호가 로거 (연구용 기록 전용, 매매·알림 무관): 'trigger_quotes' 표 (collector/triggerlog.py). False = 끔
    trigger_quote_max_per_min: int = 20     # 호가 요청 상한 (분당) — 넘치면 보내지 않고 '미확인'으로 기록
    trigger_start_delay_s: float = 10.0     # 감지 뒤 이 시간 안에 요청 못 보내면 미확인(지연)
    trigger_fresh_s: float = 15.0           # 호가 기준 시각이 응답 수신보다 이 이상 오래되면 신선하지 않음(미확인)
    price_sweep_seconds: float = 3.0   # 전 종목 현재가를 이 간격으로 따로 훑어 움직이기 시작한 종목을 바로 실시간 구독 (0 = 끔)
    fast_scan_seconds: int = 2      # 거래대금·거래량 실시간 랭킹을 이 간격으로 봐서 새로 든 종목을 바로 실시간 구독 (0 = 끔)
    realtime_alerts: bool = True     # 웹소켓 체결로 실시간 알림 (계정당 연결 2개 중 1개 사용, 끊기면 1분 확인으로 대체)
    halt_alerts: bool = True         # 뉴스 대기 거래정지가 뜨면 바로 알림 + 실시간 구독 (재개 순간 거래 터짐을 잡게)
    pre_open_watch: bool = True      # 03:55 ET: 데이마켓에서 움직인 종목을 '프리 개장 주목' 으로 다시 알리고 실시간 구독 고정
    rt_min_dollar_after: float = 2e4
    rt_surge_after: float = 2.5
    # 실시간 '거래 터짐' 알림 기준은 세션마다 따로 (2026-11-04): 60초 거래대금 최소 $ · 직전 30분 분당 평균 대비 거래량 배수.
    # 데이·프리는 거래가 얇아서 정규장 기준($5만·3.5배)으로는 거의 안 걸린다. 정규장·애프터는 예전 값 그대로. 첫 추정치 — 며칠 보며 조정.
    rt_min_dollar_by_session: dict = field(default_factory=lambda: {"DAY": 2e4, "PRE": 3e4, "REGULAR": 5e4, "AFTER": 2e4})
    rt_surge_by_session: dict = field(default_factory=lambda: {"DAY": 2.5, "PRE": 3.0, "REGULAR": 3.5, "AFTER": 2.5})
    rt_min_dollar_3m: float = 0.0
    tv_gap_alerts: bool = True       # LS 시세가 없는 미국 17~20시(한국 07~10시)에 트레이딩뷰 스냅샷으로 '거래 터짐' 알림 (2026-11-19)
    second_wave_min_minutes: int = 5
    second_wave_max_drop_pct: float = 8.0
    rt_cooldown_seconds: int = 180     # 같은 종목 실시간 알림 재발송 최소 간격 (기존 600초는 너무 느림)
    rt_min_dollar: float = 5e4       # 최근 60초 거래대금 이상이거나
    rt_min_turnover: float = 0.5     # 최근 60초 회전율(%) 이상이고 (이때도 거래대금은 rt_min_turn_dollar 이상)
    rt_min_turn_dollar: float = 1e4  # 발행주식이 아주 적으면 $2천으로도 회전율이 차서 — 회전율 조건의 최소 거래대금
    rt_surge: float = 3.5            # 최근 60초 거래량이 그 종목 직전 30분 분당 평균의 이만큼 배 이상이면 알림 (등락률은 안 봄)
    spike_min_dollar: float = 5000.0  # 1분 급등·급락 이벤트: 그 2분 거래대금이 이만큼은 돼야 (얇은 체결 소음 제외)
    # 애프터마켓은 거래가 느릿느릿 쌓여서 1분 급등(spike_up) 기준(+4%)에 거의 안 걸린다 — 정규장 종가 대비
    # 누적으로 이만큼 올랐으면 따로 잡는다 (early20 의 애프터마켓 버전)
    after_move_pct: float = 10.0
    # '사부작사부작' 지속 관심: 한 번 크게 터지진 않지만 거래대금 랭킹에 꾸준히 올라와 있는 종목 (poll_rankings 가
    # 이미 채우는 테이블을 재사용 — API 호출 추가 없음). 숫자는 백테스트 전 초안.
    steady_window_hours: float = 2.0     # 이 시간 동안의 랭킹 기록을 본다
    steady_rank_cutoff: int = 30         # 유니버스 내 거래대금 랭킹 상위 N위 안에 들었는지
    steady_min_ratio: float = 0.5        # 그 기간 폴링 중 이 비율 이상 랭킹에 있었으면 '꾸준함'
    steady_min_polls: int = 6           # 폴링 기록이 이보다 적으면(세션 시작 직후) 판단 보류
    steady_cooldown_hours: float = 6.0   # 같은 종목 재알림 간격 (11/02: 1→6시간, 하루 60건 → 종목당 1~2번)
    precursor_daily_alert: int = 10  # 장 마감 뒤 점수 계산이 끝나면 상위 N종목 목록 알림 (0 = 끔)
    vsignal: bool = True             # 가상 매매 알림 (실제 주문 없음) — 전략 정의는 pennybot/vstrat.py
    keep_days: int = 20            # 고가 +keep_min_run% 급등주는 이 거래일 수만큼 계속 감시 (며칠 뒤 다시 오르는 경우)
    keep_min_run: float = 50.0
    vsignal_near_tp: float = 2.0     # 고점 수익이 (익절 − 이만큼)%p 이상 갔다가
    vsignal_near_back: float = 2.0   # 고점 수익보다 이만큼 %p 밀리면 정리 (목표 앞에서 못 뚫고 빠질 때). 0 = 끔
    vsignal_strategies: list = field(default_factory=lambda: ["S1", "S2", "S3", "S4", "S5", "S6"])
    archive_1m: bool = True          # 정규장이 끝나면 오늘 감시·매매한 종목의 하루치 1분봉을 research.db 에 저장 (나중에 검증·보완용)
    short_data: bool = True          # 공매도(FINRA)·대차(IBKR)·SSR·Reg SHO·거래정지 수집
    borrow_poll_minutes: int = 30    # IBKR 대차 파일은 15분마다 갱신
    halts_poll_minutes: int = 1
    short_daily_poll_minutes: int = 60   # FINRA·SSR·Reg SHO 일별 파일 (나오면 한 번만 저장)
    news_feeds: list = field(default_factory=list)   # 비우면 news.DEFAULT_FEEDS
    universe_refresh_hours: int = 24
    admit_rank_max: int = 30             # 급등률·거래량·거래대금 순위 이 등수 안에 들면 감시 목록에 바로 편입 (11/03, 조건 기반)
    research_auto: bool = True       # 휴장 중(주말 포함) 틈틈이 python -m pennybot research 를 자동으로 다시 돌려 과거 급등주 패턴(분석 탭)을 최신화
    research_refresh_days: int = 7   # 이 날짜 간격으로 (휴장 중에만 시작, 장중엔 안 건드림)
    db_cleanup: bool = True          # 하루에 한 번 오래된 원시 데이터를 지워 market.db 가 무한정 커지는 것을 막음
    db_retain_tick_days: int = 14    # prices/quotes/rankings/events (틱·호가·랭킹 원본) 보관 기간
    db_retain_price_days: int = 7    # prices (전 종목 20초 가격, 하루 250~460만 행으로 가장 큼) 보관 기간 — 호가·순위보다 짧게
    db_retain_bar_days: int = 400    # bars_1m (1분봉, 백테스트·signal-audit 재료) 보관 기간 — 길게


@dataclass
class TradingConfig:
    """세션 매매 엔진 (python -m pennybot trade). 숫자는 모두 백테스트 전 초안."""
    db_path: str = "state/trading.db"
    paper_cash: float = 2000.0
    min_price: float = 0.50
    max_price: float = 5.00
    max_spread_pct: float = 3.0          # 세션별 설정에 없는 세션의 기본값
    # 세션마다 참가자·유동성이 다르다. 정규장 유동성을 100 이라 하면 프리장 80·애프터 50·데이마켓(한국 낮,
    # 미국인 거의 없이 알고리즘 위주) 30 정도로 보고, 유동성이 낮을수록 스프레드 상한을 느슨하게 (반비례).
    # 숫자는 전부 백테스트 전 초안, 조정 필요.
    max_spread_pct_by_session: dict = field(default_factory=lambda: {
        "REGULAR": 1.5, "PRE": 2.0, "AFTER": 3.0, "DAY": 5.0})
    entry_cutoff_minutes: int = 30       # 데이마켓 종료 30분 전부터 신규 매수 중단
    scan_minutes: int = 5            # (예전 설정, scan_seconds 가 우선)
    scan_seconds: int = 3           # 전략 스캔 간격 (틱은 0.5초, 진입 신호는 1분/5분봉 기준)
    tick_seconds: float = 0.5       # 매매 엔진 틱 간격 (주문·청산 확인)
    forced_exit_minutes: int = 60        # 정규장 개장 후 N분에 전량 청산
    entry_ttl_seconds: int = 60          # 매수 지정가 미체결 시 취소
    entry_reprice_limit: int = 1         # 취소 전에 최우선 매도호가로 한 번 따라가 볼 횟수 (0 = 예전처럼 바로 취소)
    entry_chase_pct: float = 2.0         # 그때 허용하는 추격폭 (처음 지정가 대비 %). 넘으면 체결 포기
    fill_flush_seconds: int = 15
    chase_guard: bool = True              # 고점 −1% 이내이면서 VWAP +3% 이상(수직 추격)이면 진입 건너뜀
    chase_guard_high_pct: float = 1.0     # '고점 근처' 기준 (%)
    chase_guard_vwap_pct: float = 3.0     # 'VWAP 위' 기준 (%)
    add_on: bool = True                   # 보유 종목이 이익 중일 때 수급 신호가 또 오면 추가매수
    add_on_min_gain_pct: float = 3.0      # 추가매수 최소 평가이익 (%)
    add_on_max_per_symbol: int = 1        # 종목당 추가매수 횟수
    add_on_window_minutes: int = 10       # 최근 이 시간 안 수급 신호만
    add_on_qty_ratio: float = 0.5         # 기존 수량의 이 비율만큼 추가
    signal_alerts: bool = True           # 후보가 잡혀 주문 직전에 텔레그램으로 '수급 신호' 알림
    signal_alert_minutes: int = 10       # 같은 종목·같은 셋업 신호는 이 간격으로만         # 부분 체결 알림을 이 시간만큼 모아 한 줄로 보낸다 (1주씩 체결되면 알림 폭주)
    stop_loss_pct_override: float = 50.0  # 0 이 아니면 셋업 손절 대신 진입가 × (1 − x%) 하드 손절 (50 = −50%)
    no_rebound_minutes: int = 0          # 0 = 끔. 체결 후 이 시간이 지나도 반등·매집이 없으면 시간 손절
    no_rebound_skip_day: bool = False    # 데이마켓 진입 건은 '반등·매집 없음' 규칙을 적용하지 않음 (낮에는 수급 신호가 없어서)
    no_rebound_high_pct: float = 3.0     # '반등'으로 인정하는 고점 기준 (진입가 대비 %)
    take_profit_pct_override: float = 0.0  # 0 이 아니면 셋업 목표가 대신 진입가 × (1 + x%)
    trail_from_high_pct: float = 0.0     # 0 이 아니면 고점 대비 이만큼 밀리면 익절 (2 = −2%)
    trail_min_gain_pct: float = 10.0      # 고점이 진입가보다 이만큼(%, +) 오른 뒤에만 트레일링 익절 (0 = 제한 없음)
    flatten_kst: str = ""                # "08:50" 이면 매일 이 시각(KST) 전량 청산 (빈 값 = morning_flatten_et 사용)
    entry_cutoff_kst: str = ""           # "08:20" 이면 이 시각~flatten 사이 신규 진입 중단
    max_unfilled_entries: int = 0        # 0 = 끔. (예전: 같은 종목 3번 미체결이면 그날 제외 — 사용자 요청으로 삭제)
    exit_reprice_seconds: int = 15       # 매도 지정가 재호가 주기
    exit_slippage_pct: float = 1.0       # 강제 청산 매도가 = bid × (1 − x%)
    max_exit_reprices: int = 3           # 정규장에서 이 횟수 넘게 안 팔리면 최종 청산가로
    final_exit_slippage_pct: float = 5.0 # 최종 청산 지정가 = bid × (1 − x%). 호가가 아예 없을 때만 시장가
    day_open_wait_minutes: int = 15      # 데이마켓 개장 직후 호가가 얇을 때는 매수하지 않음
    min_book_ratio: float = 0.3          # 최우선 매도 잔량이 주문 수량의 30% 이상일 때만 (아니면 수량 축소)
    stale_alert_minutes: int = 30        # 강제 청산 시각이 이만큼 지나도 남아 있으면 알림
    # 11/19 전략 7개 공통 하드 필터 (trading/rules7.py): 가격 · 스프레드 · 직전 5분 거래대금 · 최근 오퍼링 · 거래정지 해제 직후
    hard_filter_strategies: list = field(default_factory=lambda: ["pump", "catalyst_pullback", "news", "scalp", "runner_overnight",
                                                                   "squeeze", "reversal",
                                                                   "premarket_turnover_breakout", "open_vwap_hold",
                                                                   "overnight_no_dilution_hold", "offering_support_bounce",
                                                                   "theme_chain"])
    hard_min_price: float = 0.3
    hard_max_price: float = 15.0
    hard_max_spread_pct: float = 3.0
    hard_min_dollar_5m: float = 3e4
    hard_offering_days: int = 7
    hard_halt_resume_minutes: int = 3
    stale_exit_hours: float = 3.0        # 체결가가 이 시간 동안 stale_move_pct 넘게 안 움직이면 '변동없음'으로 청산
    stale_move_pct: float = 1.0          # 이 % 안에서만 움직였으면 '변동없음'으로 친다
    deadline_extend_hours: float = 4.0   # 11/27: 강제 청산 시각에 상승 추세면 이 시간까지 더 들고 간다 (0 = 끔)
    deadline_extend_dd_pct: float = 3.0  # 상승 추세 판정: 고점 대비 이 % 넘게 밀리면 추세 끝
    dump_min_dd_pct: float = 3.0         # '하락'으로 볼 최소 낙폭(고점 대비 %). 이보다 덜 밀리면 횡보로 보고 청산 안 함
    dump_vol_x: float = 2.0              # 최근 5분 평균 거래량 / 직전 60분 평균 — 이 배 이상이어야 '물량 던지기'
    dump_dollar_x: float = 2.0           # 최근 5분 평균 거래대금 / 직전 60분 평균 — 거래량과 함께 봐야 진짜 던지기
    volume_climax_min_gain_pct: float = 10.0  # 이만큼 오른 뒤에만 거래량 클라이맥스 청산을 본다
    volume_climax_vol_x: float = 5.0     # 1분 거래량이 앞 N봉 평균의 이 배 이상이어야 클라이맥스
    volume_climax_wick_ratio: float = 0.5  # 윗꼬리가 봉 전체 범위의 이 비율 이상이어야 '매수 클라이맥스'
    volume_climax_bars: int = 30         # 거래량 평균을 낼 앞쪽 1분봉 수
    morning_flatten_et: str = "09:00"    # 정규장 전 이 시각(ET)부터는 전략 상관없이 전량 강제 청산
    session_transition_buffer_minutes: int = 3   # 세션 전환 전후 이 시간 동안은 장통합 호가 오류 때문에 손절 보류
    fee_pct: float = 0.1                 # 매매 수수료 % (실거래는 시작할 때 토스 /commissions 값으로 덮어씀)
    use_stream: bool = True              # 토스 웹소켓(호가·체결·내 주문 이벤트). 끊기면 자동으로 REST
    stream_max_age_seconds: float = 2.0  # 웹소켓 호가가 이보다 오래되면 REST 호가
    order_poll_fallback_seconds: int = 5  # 웹소켓 연결 중에도 주문을 이 주기로는 REST 확인
    # 서버 손절 안전망: 보유 중에는 토스 조건주문(모든 세션 발동)으로 손절가 아래에 매도를 걸어 둔다.
    # PC·봇이 꺼져도 동작. 평소에는 봇의 손절이 먼저 나가도록 손절가보다 buffer 만큼 아래
    backstop: bool = True
    backstop_buffer_pct: float = 3.0
    backstop_slippage_pct: float = 8.0   # 발동 시 지정가 = 감시가 × (1 − 8%) (급락 중에도 체결되게)
    backstop_check_seconds: int = 60
    # 리스크
    max_position_usd: float = 300.0
    max_position_pct: float = 0.05       # 계좌의 5%
    risk_per_trade_pct: float = 0.01     # 손절 시 손실 계좌의 1%
    max_open_positions: int = 12        # 0 = 전체 동시 보유 종목 수 제한 없음
    max_daily_loss_usd: float = 150.0
    max_daily_loss_pct: float = 0.03     # 일 손실 -3% 킬 스위치 (config.yaml에서 0.03 적용)
    max_weekly_loss_usd: float = 400.0   # 최근 7일 실현 손실이 이만큼이면 신규 매수 중단 (0 = 끔)
    loss_streak_stop: int = 4            # N연속 손실이면 (0 = 끔)
    loss_streak_cooldown_hours: int = 24 # 마지막 손실 후 이 시간 동안 신규 매수 쉼
    reentry_block_minutes: int = 0       # 손실·물량 던지기로 청산한 종목을 되사지 않고 쉬는 분 (0=끔)
    auto_disable_trades: int = 20        # 최근 N회 평균 손익이 음수면 그 전략 자동 정지
    notify_webhook: str = ""             # 디스코드/슬랙 웹훅 (환경변수 PENNYBOT_WEBHOOK 우선)
    telegram_token: str = ""             # 텔레그램 봇 토큰·내 chat id: 환경변수 PENNYBOT_TELEGRAM_TOKEN / _CHAT
    telegram_chat: str = ""
    daily_report: bool = True            # 영업일이 끝나면 일일 리포트 (알림 + state/reports/ 파일)
    daily_report_time_kst: str = "07:30" # 한국 시간 이 시각 이후에 보냄 (정규장은 새벽 5~6시에 끝나므로). "00:00" = 끝나자마자
    strategies: dict = field(default_factory=lambda: {
        # gap_risk_pct: 밤사이 최악의 갭(%) — 수량은 손절폭이 아니라 이 갭을 기준으로 정한다
        # runner_overnight / dilution_catalyst / day_ignition: 사용자 요청으로 기본 꺼짐 (2026-10-31)
        "runner_overnight": {"enabled": True, "budget_pct": 0.25, "max_positions": 3,
                             "min_runner_pct": 25.0, "max_close_from_high_pct": 5.0, "min_close_loc": 0.6, "min_rotation": 0.3,
                             "min_day_change_pct": -8.0, "max_day_change_pct": 15.0,
                             "take_profit_pct": 8.0, "stop_loss_pct": 20.0, "stop_loss_pct_override": 0.0,
                             "entry_discount_pct": 0.5, "gap_risk_pct": 35.0, "sell_before_open_minutes": 30,
                             "exit_after_open_minutes": 30, "scale_out_pct": 0.5, "trail_pct": 4.0,
                             "max_short_ratio": 0.5, "max_short_surge": 1.5, "max_spread_pct": 3.0, "score_need": 1},
        "dilution_catalyst": {"enabled": False, "budget_pct": 0.30, "max_positions": 3,
                              "max_runup_pct": 15.0, "entry_discount_pct": 0.5,
                              "take_profit_pct": 10.0, "stop_loss_pct": 8.0, "gap_risk_pct": 25.0,
                              "sell_before_open_minutes": 90},
        "day_ignition": {"enabled": False, "budget_pct": 0.30, "max_positions": 3,
                         "min_insider_usd": 10000, "min_move_pct": 5.0, "max_move_pct": 25.0,
                         "max_pullback_pct": 4.0, "entry_discount_pct": 0.5,
                         "take_profit_pct": 10.0, "stop_loss_pct": 7.0, "gap_risk_pct": 25.0,
                         "sell_before_open_minutes": 150},
        "day_dip": {"enabled": False, "budget_pct": 0.10, "max_positions": 2,
                    "dip_pct": 12.0, "stop_loss_pct": 8.0, "retrace": 0.5, "take_profit_pct": 10.0,
                    "no_news_days": 3, "stall_minutes": 10, "gap_risk_pct": 25.0},
        # 유일한 '장중 전용' 전략 — 정규장 중에 새로 터지는 공시·내부자 매수·실시간 수급으로 산다.
        # 나머지는 전부 데이마켓에만 사서 정규장 중엔 신규 매수를 안 하기 때문에 따로 둠. 숫자 전부 백테스트 전 초안.
        "regular_momentum": {"enabled": False, "budget_pct": 0.20, "max_positions": 3,
                             "min_insider_usd": 10000, "min_move_pct": 3.0, "max_move_pct": 20.0,
                             "max_pullback_pct": 4.0, "signal_window_minutes": 5,
                             # 정규장 마감(애프터 시작)이라고 거기서 끊지 않고 다음 데이마켓 시작 전까지 캡 → 8시간까지 둬도 됨
                             "entry_discount_pct": 1.0, "max_hold_minutes": 480,
                             "take_profit_pct": 8.0, "stop_loss_pct": 6.0, "gap_risk_pct": 15.0},
        # 데이·프리·정규·애프터 상관없이 실시간 수급 신호(거래 터짐 등)가 뜨면 바로 들어가서 목표가에 바로 턴다.
        # 숫자 전부 백테스트 전 초안 — 다른 전략들과 달리 세션 전환을 기다리지 않고 자주 돌 수 있어서 예산을 작게 잡음.
        "scalp": {"enabled": True, "budget_pct": 0.15, "max_positions": 3,
                 "signal_window_minutes": 3, "entry_discount_pct": 1.0, "max_hold_minutes": 45, "max_spread_pct": 2.5,
                 "take_profit_pct": 10.0, "stop_loss_pct": 12.0, "stop_loss_pct_override": 0.0, "gap_risk_pct": 20.0,
                 "take_profit_pct_override": 0.0, "scale_out_pct": 0.5, "trail_pct": 3.0},
        # scalp 과 같은 '세션 안 가리는' 전략이지만 반응하는 신호가 다르다 — poll_steady_flow 가 잡는 '매집'
        # (한 번에 안 터지고 꾸준히 붙는 수급) 신호에 반응해서 목표가·손절가 안 걸리면 다음 데이마켓 시작
        # 직전까지 길게 들고 간다. 숫자 전부 백테스트 전 초안.
        "steady_trend": {"enabled": False, "budget_pct": 0.15, "max_positions": 3,
                        "signal_window_minutes": 30, "entry_discount_pct": 1.0,
                        "take_profit_pct": 15.0, "stop_loss_pct": 8.0, "gap_risk_pct": 20.0},
        # 설계 문서(2026-10-28)의 당일 셋업 5개. 숫자는 백테스트 전 초안이고, 청산은 공통 규칙이 맡는다.
        "squeeze": {"enabled": True, "budget_pct": 0.10, "max_positions": 2, "entry_discount_pct": 1.0,
                    "min_short_ratio": 0.30, "min_borrow_fee": 20.0, "min_dollar": 1e6, "max_float": 2e7,
                    "min_day_change": 10.0, "take_profit_pct": 20.0, "stop_loss_pct": 18.0, "stop_loss_pct_override": 0.0,
                    "gap_risk_pct": 25.0, "scale_out_pct": 0.5, "trail_pct": 8.0, "score_need": 2},
        "news": {"enabled": True, "budget_pct": 0.15, "max_positions": 3, "entry_discount_pct": 1.0,
                 "window_minutes": 30, "min_dollar_3m": 1e5, "max_spread_pct": 2.5, "min_rvol": 3.0,
                 "max_runup_after_signal_pct": 15.0, "take_profit_pct": 8.0, "stop_loss_pct": 8.0,
                 "stop_loss_pct_override": 0.0, "max_hold_minutes": 20, "gap_risk_pct": 20.0, "score_need": 2},
        "session_gap": {"enabled": False, "budget_pct": 0.10, "max_positions": 2, "entry_discount_pct": 1.0,
                        "discount_pct": 3.0, "min_dollar": 1e6, "max_spread_pct": 3.0,
                        "take_profit_pct": 3.0, "stop_loss_pct": 50.0, "gap_risk_pct": 20.0},
        "accumulation": {"enabled": False, "budget_pct": 0.10, "max_positions": 2, "entry_discount_pct": 1.0,
                         "box_pct": 5.0, "max_atr_ratio": 0.7, "min_vol_ratio": 1.3,
                         "take_profit_pct": 20.0, "stop_loss_pct": 50.0, "gap_risk_pct": 25.0},
        "reversal": {"enabled": True, "budget_pct": 0.15, "max_positions": 2, "entry_discount_pct": 1.0,
                     "min_drop_pct": 30.0, "recover_pct": 12.0, "min_dollar": 3e6, "min_vol_ratio": 2.0,
                     "take_profit_pct": 12.0, "stop_loss_pct": 25.0, "stop_loss_pct_override": 0.0,
                     "hold_until": "session_end", "gap_risk_pct": 25.0, "score_need": 1},
        "pullback": {"enabled": False, "budget_pct": 0.40, "max_positions": 3, "max_candidates": 3,
                     "sessions": ["AFTER", "REGULAR"], "stop_loss_pct_override": 0.0,
                     "take_profit_pct": 10.0, "stop_loss_pct": 8.0, "scale_out_pct": 1.0, "trail_pct": 0.0,
                     "gap_risk_pct": 25.0},
        # 2026-11-03 모의 거래 손익으로 정리: rebound 는 데이마켓 6건 −$15.2(승률 17%)·정규장 갭 −$17.8, 애프터만 +$41.6 → 애프터만.
        "rebound": {"enabled": False, "budget_pct": 0.30, "max_positions": 2, "max_candidates": 2,
                    "block_sessions": ["DAY", "REGULAR"],
                    "take_profit_pct": 12.0, "stop_loss_pct": 50.0, "gap_risk_pct": 25.0},
        # surge: 데이 +$10.9(9건)·정규장 +$7.2·프리 +$4.2 로 플러스라 동시 보유 한도 2→4 (한도에 막힌 신호가 가장 많았음)
        "surge": {"enabled": False, "budget_pct": 0.30, "max_positions": 4, "max_candidates": 2,
                  "take_profit_pct": 20.0, "stop_loss_pct": 50.0, "scale_out_pct": 0.5, "trail_pct": 5.0,
                  "gap_risk_pct": 25.0},
        # pump: 애프터 8건 −$23.8(승률 13%), 정규장 6건 +$13.0 → 애프터 매수 차단, 한도 2→3
        "pump": {"enabled": True, "budget_pct": 0.20, "max_positions": 3, "block_sessions": ["AFTER"],
                 "entry_discount_pct": 0.5, "min_day_change": 40.0, "min_dollar": 1e6, "min_vol_ratio": 5.0,
                 "pullback_min_pct": 5.0, "pullback_max_pct": 15.0, "min_session_minutes": 20,
                 "take_profit_pct": 15.0, "stop_loss_pct": 20.0, "stop_loss_pct_override": 0.0,
                 "scale_out_pct": 0.5, "trail_pct": 6.0, "max_hold_minutes": 120, "gap_risk_pct": 25.0, "score_need": 2},
        # 2026-11-01 편향 없는 재검증(bars_1m 전체 1,758종목, 날짜순 2/3 학습·1/3 홀드아웃, 그리드 2번)으로 확인:
        # 정규장·프리마켓은 "세션 시작가 대비 +15% 터진 뒤 고점 대비 눌림목에서 받기"가 홀드아웃에서도 이김
        # (정규장 승률 63~64%·중앙값 +5~7%, 프리마켓 승률 62~67%·중앙값 +9~12%). 데이·애프터마켓은 표본이
        # 적어 그리드를 넓히면 결과가 뒤집혀(오버핏) 제외. stop/horizon 은 그리드가 두 번 다 상한을 그대로
        # 골라서(그 이상은 안 보여줘서 모름) 정확한 최적치가 아니라 두 그리드 결과의 중간값으로 보수적으로 잡음.
        "catalyst_pullback": {"enabled": True, "budget_pct": 0.25, "max_positions": 3, "min_insider_usd": 5000,
                              "min_move_pct": 3.0, "max_move_pct": 25.0, "min_pullback_pct": 3.0, "max_pullback_pct": 6.0,
                              "entry_discount_pct": 0.5, "take_profit_pct": 10.0, "stop_loss_pct": 12.0,
                              "stop_loss_pct_override": 0.0, "max_hold_minutes": 240, "sell_before_open_minutes": 150,
                              "gap_risk_pct": 20.0, "score_need": 1},
        "session_pop": {"enabled": False, "budget_pct": 0.15, "max_positions": 3,
                        "trigger_pct": 15.0, "stop_loss_pct_override": 0.0, "take_profit_pct_override": 0.0,
                        "gap_risk_pct": 25.0,
                        "by_session": {
                            "REGULAR": {"pullback_pct": 15.0, "take_profit_pct": 15.0,
                                        "stop_loss_pct": 50.0, "horizon_minutes": 180},
                            "PRE": {"pullback_pct": 20.0, "take_profit_pct": 20.0,
                                    "stop_loss_pct": 50.0, "horizon_minutes": 240},
                        }},
        # 2026-11-01 같은 방식으로 확인: "데이마켓 끝 매수 → 프리마켓 시작 매도"는 전일 거래량이 20일
        # 평균(중앙값)의 상위 25%(연구 표본 대략 7배+)인 종목만 걸렀을 때 학습·검증이 어긋나지 않았음
        # (+1.1%/+1.0%, 승률 43~45%). 승률이 50% 밑이라 소수 큰 건이 평균을 끄는 구조라 budget 작게,
        # 아직 다른 대안(완전히 다른 신호)도 검토 중이라 기본은 꺼둠 — 켤지는 session_pop 모의매매 결과를
        # 본 뒤 결정.
        # 2026-11-01 핸드오프 규칙 탐색(수수료 1.5% 차감, 3구간 모두 플러스)에서 애프터마켓만 통과: 애프터가
        # -2.7% 이하로 밀려 세션 하위 15%에 마감 → 다음 프리마켓 시작에 매도. 구간 갈수록 약해지고 실제 애프터
        # 스프레드(중앙값 10%)가 커서 max_spread_pct 로 좁은 종목만 산다 — 모의매매로 검증. 이 전략만 아침 전량
        # 청산(flatten_kst)·진입 차단(entry_cutoff_kst) 제외(KEEP_OVERNIGHT).
        "after_dip": {"enabled": False, "budget_pct": 0.10, "max_positions": 2,
                      "late_window_minutes": 25, "min_bars": 5, "max_session_ret_pct": -2.7,
                      "max_close_loc": 0.15, "max_spread_pct": 1.5, "entry_discount_pct": 0.0,
                      "stop_loss_pct_override": 0.0, "stop_loss_pct": 25.0, "take_profit_pct": 30.0,
                      "exit_after_pre_minutes": 90, "gap_risk_pct": 25.0},
        # 2026-11-05 '첫 거래량은 패스, 두 번째가 기회' 매매법의 B1(첫날 음봉 → 다음날 거래 소멸 → 첫날 종가 60% 지정가).
        # 일봉 2년 격자: 앞 1년 +4.9%(승률 64%) / 뒤 1년 +0.3%(55%) — 뒤 기간 본전 근처라 작은 예산으로 모의 검증.
        "wave2_b1": {"enabled": False, "budget_pct": 0.10, "max_positions": 3,
                     "max_box": 3.0, "quiet_dollar": 7e5, "quiet_share": 0.8, "min_vol_x": 5.0, "min_dollar": 5e5,
                     "max_d1_vol": 0.3, "limit_ratio": 0.6, "window_days": 10,
                     "take_profit_pct": 15.0, "stop_loss_pct": 30.0,
                     "stop_loss_pct_override": 0.0, "take_profit_pct_override": 0.0, "gap_risk_pct": 30.0},
        # 2026-11-27 알림 지정가(전략A): 알림가 −3% 지정가 3분(entry_ttl_seconds, 재호가 없음) → +30%/−30%/5시간 정리.
        # 수집기가 알림마다 남기는 가상 기록(vsignals A1 ORDER)을 읽어 모의 주문. 11/10~11/16 재현 +1.4%/건(불안정) —
        # 수익 검증이 아니라 모의로 쌓아 보려는 것이라 예산 작게. 매매 가격대($0.5~$5) 안의 알림만.
        # min_dv3 (2026-11-30): 매수 순간 직전 3분 거래대금이 이 밑이면 안 산다 — 거래가 거의 없는 종목은 호가 하나 튀면
        # 그게 그대로 체결가·손절가가 돼 버린다(INEO 11/30, dv3 $182 로 사자마자 0분 만에 −31% 손절). flowscore.DV3 분포
        # 하위 10%(~$650) 근처를 끊는다.
        "alert_limit": {"enabled": False, "budget_pct": 0.10, "max_positions": 0, "sizing_slots": 3,
                        "entry_ttl_seconds": 180, "sessions": ["DAY", "PRE", "REGULAR", "AFTER"],
                        "hold_until_session_end": ["DAY", "PRE", "AFTER"],
                        "entry_reprice": False, "min_price": 0.5, "max_price": 15.0, "hold_hours": 5, "min_dv3": 600.0,
                        "market_alert_kinds": ["early20", "reaccel"], "market_max_spread_pct": 2.0,
                        "market_max_chase_pct": 1.0, "market_max_drop_pct": 1.0,
                        "take_profit_pct": 30.0, "stop_loss_pct": 30.0,
                        "stop_loss_pct_override": 0.0, "take_profit_pct_override": 0.0, "gap_risk_pct": 30.0,
                        "trail_from_high_pct": 5.0, "trail_min_gain_pct": 5.0},
        # 2026-11-28 D1 깊은 눌림: 수집기 가상 전략 D1 이 '고점 −30% 도달' 신호를 내면 다른 모의 전략처럼 그때 호가로 지정가 매수(3분) →
        # 익절 +30% · 손절 −10% · 체결 2시간 뒤 정리. 이미 신호 가격보다 max_chase_pct 넘게 반등했으면 안 산다.
        "deep_limit": {"enabled": False, "budget_pct": 0.10, "max_positions": 0, "sizing_slots": 3,
                       "entry_ttl_seconds": 180, "sessions": ["DAY", "PRE", "REGULAR", "AFTER"],
                       "entry_reprice": False, "min_price": 0.01, "max_price": 15.0, "hold_hours": 2, "max_chase_pct": 10.0,
                       "min_dv3": 600.0,
                       "take_profit_pct": 30.0, "stop_loss_pct": 10.0,
                       "stop_loss_pct_override": 0.0, "take_profit_pct_override": 0.0, "gap_risk_pct": 10.0,
                       "trail_from_high_pct": 5.0, "trail_min_gain_pct": 5.0},
        # 2026-11-30 B1 고점 돌파(외부 신호 재현): 수집기 신호(precursor.breakout_signal, 새 고점+거래대금 급증+시총 $30M↑) 전용 —
        # A1(우리 알림 전체에 적용하는 공통 재현)과 신호도 매수·매도 조건도 엄연히 다른 전략. 신호가 −5% 지정가 3분 →
        # 익절 +30%·손절 −30%·2시간 뒤 무조건 정리(SWING 아님 — A1·D1·M1 과 달리 보유기한을 그대로 강제 청산한다, 그 봇도 그렇게 함).
        "breakout_mimic": {"enabled": False, "budget_pct": 0.10, "max_positions": 0, "sizing_slots": 3,
                           "entry_ttl_seconds": 180, "sessions": ["DAY", "PRE", "REGULAR", "AFTER"],
                           "entry_reprice": False, "min_price": 0.5, "max_price": 15.0, "hold_hours": 2, "min_dv3": 600.0,
                           "take_profit_pct": 30.0, "stop_loss_pct": 30.0,
                           "stop_loss_pct_override": 0.0, "take_profit_pct_override": 0.0, "gap_risk_pct": 30.0},
        "model_pick": {"enabled": False, "budget_pct": 0.10, "max_positions": 0, "sizing_slots": 3,
                       "signal_ttl_seconds": 600, "entry_ttl_seconds": 180, "hold_until_session_end": ["DAY"],
                       "entry_reprice": False, "hold_hours": 5, "max_chase_pct": 2.0, "take_profit_pct": 20.0, "stop_loss_pct": 15.0,
                       "stop_loss_pct_override": 0.0, "take_profit_pct_override": 0.0, "gap_risk_pct": 15.0,
                       "trail_from_high_pct": 5.0, "trail_min_gain_pct": 5.0},
        "day_handoff": {"enabled": False, "budget_pct": 0.10, "max_positions": 2,
                        "late_window_minutes": 120, "min_vol_ratio": 5.0, "min_dollar": 5e5,
                        "entry_discount_pct": 0.5, "stop_loss_pct_override": 0.0,
                        "stop_loss_pct": 25.0, "take_profit_pct": 20.0, "gap_risk_pct": 25.0},
        # 2026-11-19 신규 전략 5개 (실험)
        "premarket_turnover_breakout": {"enabled": True, "budget_pct": 0.10, "max_positions": 2,
                                        "min_gap_pct": 20.0, "max_gap_pct": 100.0, "min_turnover_pct": 50.0,
                                        "min_dollar": 1e6, "box_minutes": 30, "score_need": 2,
                                        "stop_loss_pct": 8.0, "take_profit_pct": 10.0, "scale_out_pct": 0.5,
                                        "trail_pct": 5.0, "gap_risk_pct": 20.0},
        "open_vwap_hold": {"enabled": True, "budget_pct": 0.10, "max_positions": 2,
                           "min_gap_pct": 20.0, "pullback_minutes": 30, "exit_minutes": 55, "score_need": 2,
                           "stop_loss_pct": 7.0, "take_profit_pct": 9.0, "gap_risk_pct": 15.0},
        "overnight_no_dilution_hold": {"enabled": True, "budget_pct": 0.15, "max_positions": 2,
                                       "min_runner_pct": 50.0, "max_close_from_high_pct": 5.0, "offering_days": 7,
                                       "min_dollar": 1e6, "max_float": 2e7, "min_short_ratio": 0.3, "score_need": 2,
                                       "stop_loss_pct": 10.0, "take_profit_pct": 15.0, "gap_risk_pct": 25.0},
        "offering_support_bounce": {"enabled": True, "budget_pct": 0.05, "max_positions": 1,
                                    "offer_near_pct": 3.0, "return_pct": 3.0, "min_dollar_3m": 1e5,
                                    "offering_window_hours": 24, "exit_minutes": 60, "score_need": 2,
                                    "stop_loss_pct": 5.0, "take_profit_pct": 11.0, "gap_risk_pct": 30.0},
        "theme_chain": {"enabled": True, "budget_pct": 0.05, "max_positions": 1,
                        "theme_window_minutes": 30, "min_theme_count": 2, "min_move_pct": 30.0, "min_rvol": 2.0,
                        "offering_days": 7, "exit_minutes": 40, "score_need": 2,
                        "stop_loss_pct": 6.0, "take_profit_pct": 8.0, "gap_risk_pct": 25.0},
    })

    def spread_cap(self, session: str) -> float:
        return self.max_spread_pct_by_session.get(session, self.max_spread_pct)


@dataclass
class Config:
    mode: str = "paper"              # paper | live
    watchlist: list[str] = field(default_factory=list)
    poll_seconds: int = 20
    paper_cash: float = 2000.0
    state_dir: str = "state"
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    screener: ScreenerConfig = field(default_factory=ScreenerConfig)
    collector: CollectorConfig = field(default_factory=CollectorConfig)
    trading: TradingConfig = field(default_factory=TradingConfig)
    toss: TossConfig = field(default_factory=TossConfig)
    sec_user_agent: str = ""
    dashboard_password: str = ""     # 있으면 대시보드에 비밀번호 (외부 주소로 열 때 필수)

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def auto_watchlist(self) -> bool:
        return self.watchlist == ["AUTO"]


def _trading(d: dict) -> TradingConfig:
    """전략별 설정은 기본값 위에 덮어쓴다 (일부 키만 바꿔도 되게). 사라진 키는 무시 (_known 과 동일)."""
    d = dict(d)
    over = d.pop("strategies", {}) or {}
    t = _known(TradingConfig, d)
    for name, params in over.items():
        t.strategies[name] = {**t.strategies.get(name, {}), **(params or {})}
    return t


def _known(cls, d: dict):
    """예전 설정 파일의 사라진 키(엔드포인트 경로 등)는 무시한다."""
    names = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in d.items() if k in names})


def _watchlist(v) -> list[str]:
    """'auto' → 스크리너 결과 사용, 리스트 → 수동 감시종목."""
    if isinstance(v, str):
        return ["AUTO"] if v.lower() == "auto" else [v.upper()]
    return [s.upper() for s in v]


def load_config(path: str | Path = "config.yaml") -> Config:
    load_dotenv()
    raw: dict = {}
    p = Path(path)
    if p.exists():
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}

    cfg = Config(
        mode=raw.get("mode", "paper"),
        watchlist=_watchlist(raw.get("watchlist", "auto")),
        poll_seconds=int(raw.get("poll_seconds", 20)),
        paper_cash=float(raw.get("paper_cash", 2000.0)),
        state_dir=raw.get("state_dir", "state"),
        strategy=_known(StrategyConfig, raw.get("strategy", {})),
        risk=_known(RiskConfig, raw.get("risk", {})),
        screener=_known(ScreenerConfig, raw.get("screener", {})),
        collector=_known(CollectorConfig, raw.get("collector", {})),
        trading=_trading(raw.get("trading", {})),
        toss=_known(TossConfig, raw.get("toss", {})),
    )
    # 비밀값은 환경변수로만 받는다 (yaml에 커밋 금지)
    cfg.toss.client_id = os.getenv("TOSS_CLIENT_ID", "")
    cfg.toss.client_secret = os.getenv("TOSS_CLIENT_SECRET", "")
    cfg.toss.account = os.getenv("TOSS_ACCOUNT", "")
    cfg.sec_user_agent = os.getenv("SEC_USER_AGENT", "")
    cfg.trading.notify_webhook = os.getenv("PENNYBOT_WEBHOOK", cfg.trading.notify_webhook)
    cfg.trading.telegram_token = os.getenv("PENNYBOT_TELEGRAM_TOKEN", "")
    cfg.trading.telegram_chat = os.getenv("PENNYBOT_TELEGRAM_CHAT", "")
    cfg.dashboard_password = os.getenv("PENNYBOT_DASHBOARD_PASSWORD", "")

    # 실거래는 yaml + 환경변수 이중 확인
    if cfg.is_live and os.getenv("PENNYBOT_LIVE_CONFIRM") != "YES":
        raise SystemExit(
            "mode=live 이지만 PENNYBOT_LIVE_CONFIRM=YES 가 설정되지 않았습니다. 실거래를 중단합니다."
        )
    return cfg
