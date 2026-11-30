from pennybot.trading import flowscore, messages as msg


def _q(bars, shares=1_000_000, adv=(100_000,) * 20):
    def q(sql, args=()):
        if "bars_1m" in sql:
            return bars
        if "stock_info" in sql:
            return [(shares,)] if shares else []
        if "daily_bars" in sql:
            return [(v,) for v in adv]
        return []
    return q


def test_metrics_and_score_rise_with_flow():
    quiet = flowscore.metrics(_q([(1.0, 10)] * 30), "AAA", "2026-11-27T02:00:00+00:00")
    hot = flowscore.metrics(_q([(1.0, 20_000)] * 30), "AAA", "2026-11-27T02:00:00+00:00")
    assert quiet["dv3"] == 30 and hot["dv3"] == 60_000
    assert abs(hot["turn3"] - 6.0) < 1e-9                       # 3분 60,000주 ÷ 100만주
    assert abs(hot["rvol"] - 600.0) < 1e-6                      # 30분 60만주 ÷ 일평균 10만주 = 600%
    assert flowscore.score(hot) > 80 > 30 > flowscore.score(quiet)      # 거래대금 $6만은 과거 분포 72% 수준이라 평균 86
    assert "회전율 6.00%" in flowscore.text(hot) and "$60,000" in flowscore.text(hot)


def test_metrics_missing_or_garbage_data_gives_none():
    assert flowscore.metrics(_q([]), "AAA", "x") is None
    assert flowscore.metrics(lambda sql, args=(): [("PEN", 1.0, "t", "r", 1.0)], "AAA", "x") is None   # 엉뚱한 행 모양
    assert flowscore.score(None) is None and flowscore.score({"dv3": 100.0}) is None            # 지표 1개면 점수 안 냄
    assert flowscore.metrics(lambda *a: 1 / 0, "AAA", "x") is None                              # 예외도 삼킨다


def test_signal_message_shows_flow_score_and_basis():
    flow = flowscore.text({"dv3": 12000.0, "turn3": 0.5, "rvol": 3.0})
    text = msg.signal("alert_limit", "GDHG", 0.0667, "A1 눌림 지정가", "DAY", 62.0, flow=flow)
    assert "수급 점수 62/100" in text and "📊 3분 거래대금 $12,000" in text
    assert "점수 7" in msg.signal("scalp", "PEN", 1.0, "수급", "PRE", 7.0)                       # flow 없으면 예전 형식
