from datetime import date

from pennybot.config import TradingConfig
from pennybot.trading.control import Control
from pennybot.trading.journal import Journal
from pennybot.trading.risk import Account, Risk

D = date(2026, 11, 27)


def test_model_pick_has_no_holding_cap_but_sizes_by_slots(tmp_path):
    """M1(모델 픽)은 동시 보유 한도가 없다 (0). 예산은 sizing_slots 로 나눠서 한 주문이 예산을 다 먹지 않는다."""
    tcfg = TradingConfig()
    p = tcfg.strategies["model_pick"]
    assert p["max_positions"] == 0 and p["sizing_slots"] == 3
    assert p["hold_until_session_end"] == ["DAY"]                       # 주문도 데이마켓이 끝날 때까지 유지
    p["enabled"] = True
    tcfg.max_open_positions = 0
    risk = Risk(tcfg, Journal(tmp_path / "m1.db"), Control(tmp_path))
    held = [{"strategy": "model_pick", "symbol": f"S{i}"} for i in range(8)]      # 이미 8종목 보유
    assert risk.can_enter("model_pick", "NEW", str(D), held) is None
    tcfg.max_position_usd, tcfg.max_position_pct = 1e9, 1.0                          # 금액 상한은 이 테스트와 무관
    assert risk.size("model_pick", 1.0, 0.85, Account(10_000, 10_000)) == int(10_000 * p["budget_pct"] / 3)
