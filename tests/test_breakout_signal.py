from datetime import datetime, timedelta, timezone

from pennybot.precursor import breakout_signal

T0 = datetime(2026, 11, 5, 14, 30, tzinfo=timezone.utc)


def _bars(n, last_high=1.0, last_close=1.0, last_vol=100.0):
    """n분짜리 조용한 1분봉 뒤 마지막 봉만 돌파 모양으로 바꾼다."""
    out = []
    for i in range(n):
        ts = (T0 + timedelta(minutes=i)).isoformat()
        out.append((ts, 1.0, 1.0, 1.0, 1.0, 100.0))
    out[-1] = (out[-1][0], 1.0, last_high, 1.0, last_close, last_vol)
    return out


def test_breakout_needs_new_high_and_big_move():
    assert breakout_signal(_bars(20), 1.0, 1e8) is None                 # 조용한 그대로면 신호 없음
    bo = breakout_signal(_bars(20, last_high=1.30, last_close=1.30, last_vol=2_000_000), 1.0, 1e8)
    assert bo is not None and round(bo["chg"]) == 30 and bo["mcap"] == 1.30 * 1e8


def test_breakout_rejects_small_mcap():
    # 시총 $30M 미만 (가격 1.30 × 발행주식 1천만 = $13M) 이면 신호가 꺼진다
    assert breakout_signal(_bars(20, last_high=1.30, last_close=1.30, last_vol=2_000_000), 1.0, 1e7) is None


def test_breakout_rejects_low_dollar_volume_or_weak_15min():
    bars = _bars(20, last_high=1.30, last_close=1.30, last_vol=10.0)       # 5분 거래대금 부족
    assert breakout_signal(bars, 1.0, 1e8) is None
    bars2 = _bars(20, last_high=1.26, last_close=1.26, last_vol=2_000_000)
    bars2[4] = (bars2[4][0], 1.0, 1.25, 1.0, 1.25, 100.0)                   # 15분 전에 이미 다 올라 있어 r15 부족
    assert breakout_signal(bars2, 1.0, 1e8) is None


def test_breakout_needs_enough_bars_and_shares():
    bo = breakout_signal(_bars(20, last_high=1.30, last_close=1.30, last_vol=2_000_000), 1.0, None)
    assert bo is None
    assert breakout_signal(_bars(5, last_high=1.30, last_close=1.30, last_vol=2_000_000), 1.0, 1e8) is None
