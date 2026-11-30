"""역분할·액면분할 방어. 분할이 일어나면 가격이 한 순간에 몇십 배 뛰거나(역분할) 몇 분의 1로 떨어지는데(액면분할),
그대로 두면 모의 매매가 '+4000% 익절' 같은 가짜 손익을 기록한다 (11/24 RBNE 1:70, 11/27 GMEX 1:20).

* `jump(prev, new)` — 두 가격 사이가 3배 넘게 오르거나 1/3 밑으로 떨어졌나 (순수 함수, 수집기 가상 신호에서 쓴다)
* `GuardedMarket` — 모의 거래소가 보는 시세를 감싼다. 최근(3분 안) 가격에서 이만큼 뛰면 분할로 보고 그 종목 가격에
  보정 배수를 곱해 '가격이 이어지는 것처럼' 돌려준다. 보정 배수는 파일에 저장해 재시작해도 이어진다.
한계: 호가를 한참 못 본 사이(밤새)에 일어난 분할은 못 잡는다. 진짜 3배 급등이 3분 안에 한 번에 오면 오탐 — 그땐 가격이 눌려 보인다.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace
from pathlib import Path

log = logging.getLogger("pennybot.splitguard")
RATIO = 3.0
FRESH_SECONDS = 180


def jump(prev: float, new: float, ratio: float = RATIO) -> bool:
    return bool(prev and new and prev > 0 and new > 0 and (new / prev >= ratio or new / prev <= 1 / ratio))


class GuardedMarket:
    def __init__(self, market, path: str | Path, notify=None, clock=time.time):
        self.market, self.path, self.notify, self.clock = market, Path(path), notify, clock
        self.factor: dict[str, float] = {}
        self.ref: dict[str, tuple[float, float]] = {}        # 종목 → (보정 후 가격, 시각)
        if self.path.exists():
            try:
                self.factor = {k: float(v) for k, v in json.loads(self.path.read_text(encoding="utf-8")).items()}
            except Exception:
                log.warning("분할 보정 파일 읽기 실패 — 무시")

    def __getattr__(self, name):                              # book 말고는 그대로 넘긴다
        return getattr(self.market, name)

    def book(self, symbol: str):
        b = self.market.book(symbol)
        px = b.mid if b.has_quote else b.last
        if not px or px <= 0:
            return b
        f = self.factor.get(symbol, 1.0)
        now = self.clock()
        ref = self.ref.get(symbol)
        if ref and now - ref[1] <= FRESH_SECONDS and jump(ref[0], px * f):
            newf = ref[0] / px                                # 가격이 이어지게 하는 배수
            log.warning("분할 의심 %s: %.4f → %.4f (보정 ×%.5g)", symbol, ref[0], px * f, newf)
            self.factor[symbol] = f = newf
            self._save()
            if self.notify:
                try:
                    self.notify(symbol, ref[0], px, newf)
                except Exception:
                    log.debug("분할 알림 실패", exc_info=True)
        self.ref[symbol] = (px * f, now)
        if f == 1.0:
            return b
        return replace(b, bid=b.bid * f, ask=b.ask * f, last=b.last * f,
                       bid_size=b.bid_size / f if f else b.bid_size, ask_size=b.ask_size / f if f else b.ask_size)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.factor), encoding="utf-8")
