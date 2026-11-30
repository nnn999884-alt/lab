"""역분할·액면분할 방어."""
from pennybot.splitguard import GuardedMarket, jump
from pennybot.trading.exchange import Book


class M:
    def __init__(self):
        self.px = 0.04

    def book(self, sym):
        return Book(sym, self.px * 0.99, self.px * 1.01, 100, 100, self.px)


def test_jump():
    assert jump(0.039, 2.78) and jump(2.7, 0.12) and not jump(1.0, 1.5) and not jump(0, 5)


def test_reverse_split_is_smoothed_and_persisted(tmp_path):
    m, t = M(), [1000.0]
    g = GuardedMarket(m, tmp_path / "f.json", clock=lambda: t[0])
    assert abs(g.book("RBNE").bid - 0.0396) < 1e-9
    t[0] += 30
    m.px = 2.78                                         # 1:70 역분할
    b = g.book("RBNE")
    assert abs(b.mid - 0.04) < 1e-6                     # 가격이 이어진 것처럼
    t[0] += 30
    m.px = 2.92                                         # 이후 진짜 +5% 는 그대로 반영
    assert abs(g.book("RBNE").mid / 0.04 - 1.05) < 0.01
    g2 = GuardedMarket(m, tmp_path / "f.json", clock=lambda: t[0] + 9999)   # 재시작해도 보정 유지
    assert abs(g2.book("RBNE").mid / 0.04 - 1.05) < 0.01


def test_stale_reference_is_not_treated_as_split(tmp_path):
    m, t = M(), [0.0]
    g = GuardedMarket(m, tmp_path / "f.json", clock=lambda: t[0])
    g.book("X")
    t[0] += 3600                                        # 한 시간 뒤 3배 — 진짜 갭일 수 있어 건드리지 않는다
    m.px = 0.2
    assert abs(g.book("X").mid - 0.2) < 1e-9
