"""수급 강도 점수 (0~100) — '⚡ 수급 신호' 알림용.

알림이 뜬 순간 ① 직전 3분 거래대금 ② 직전 3분 회전율(거래량÷발행주식) ③ 직전 30분 거래량의 일평균(20일) 대비 비율을
과거 알림(2026-11-11~11-27, 첫 알림 1,131건) 분포에서의 백분위로 바꿔 평균 낸다. 높을수록 '지금 수급이 센 알림'.

주의: 수익 예측 점수가 아니다. 11/27 검증에서 이 값이 높은 알림은 크게 오를 확률(+3%↑ 32% vs 10%)과 크게 내릴 확률
(−3%↓ 38~48% vs 12~16%)이 같이 높았다 — 변동성·수급의 세기를 보여 줄 뿐 방향은 못 가린다.
"""
from __future__ import annotations

from bisect import bisect_left

# 5% 단위 분위수 (5%, 10%, … 95%) — 2026-11-11~11-27 알림 1,131건
DV3 = (182, 658, 1212, 2321, 3931, 5541, 7392, 9904, 13276, 18312, 25098, 34622, 47760, 60886, 76489, 103508,
       156692, 348685, 1019378)
TURN3 = (0.0004, 0.0009, 0.002, 0.0037, 0.0054, 0.0082, 0.0123, 0.0179, 0.0257, 0.0354, 0.0477, 0.0694, 0.0966,
         0.1512, 0.2646, 0.4592, 0.7807, 1.8137, 6.6143)
RVOL = (0.0116, 0.0271, 0.0468, 0.0694, 0.1085, 0.1626, 0.214, 0.2855, 0.397, 0.5447, 0.6928, 0.9183, 1.2779,
        1.8143, 2.606, 3.8491, 6.4674, 12.7269, 37.4769)


def _pct(cuts: tuple, v: float) -> float:
    return (bisect_left(cuts, v) + 0.5) / (len(cuts) + 1) * 100


def metrics(q, symbol: str, asof: str) -> dict | None:
    """q(sql, args) -> 행 리스트. asof(ISO 문자열) 이전 1분봉 30개 + 발행주식 + 20일 평균 거래량으로 계산. 못 구하면 None."""
    try:
        bars = q("SELECT close, volume FROM bars_1m WHERE symbol=? AND ts<=? ORDER BY ts DESC LIMIT 30", (symbol, asof))
        bars = [(float(b[0]), float(b[1])) for b in bars if len(b) == 2]
        if len(bars) < 3:
            return None
        out = {"dv3": sum(c * v for c, v in bars[:3])}
        vol3, vol30 = sum(v for _, v in bars[:3]), sum(v for _, v in bars)
        sh = q("SELECT shares FROM stock_info WHERE symbol=?", (symbol,))
        if sh and len(sh[0]) == 1 and sh[0][0]:
            out["turn3"] = vol3 / float(sh[0][0]) * 100
        adv = q("SELECT volume FROM daily_bars WHERE symbol=? ORDER BY d DESC LIMIT 20", (symbol,))
        adv = [float(a[0]) for a in adv if len(a) == 1 and a[0]]
        if adv:
            out["rvol"] = vol30 / (sum(adv) / len(adv)) * 100          # 30분 거래량 ÷ 20일 평균 일거래량 (%)
        return out
    except Exception:
        return None


def score(m: dict | None) -> float | None:
    """백분위 평균(0~100). 지표가 2개 미만이면 None."""
    if not m:
        return None
    parts = [_pct(t, m[k]) for k, t in (("dv3", DV3), ("turn3", TURN3), ("rvol", RVOL)) if m.get(k) is not None]
    return round(sum(parts) / len(parts)) if len(parts) >= 2 else None


def text(m: dict | None) -> str | None:
    """메시지에 붙일 한 줄 — 점수의 근거."""
    if not m:
        return None
    bits = [f"3분 거래대금 ${m['dv3']:,.0f}"]
    if m.get("turn3") is not None:
        bits.append(f"회전율 {m['turn3']:.2f}%")
    if m.get("rvol") is not None:
        bits.append(f"30분 거래량 일평균의 {m['rvol']:.1f}%")
    return " · ".join(bits)
