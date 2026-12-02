"""카메라 시계 · 셔터 시차 계산 (장치 호출 없음 → 장비 없이 시험할 수 있다).

- CameraClock: 카메라 하나의 (프레임 번호, 카메라 시각, PC 도착 시각) 을 모아 카메라 시각을 PC 시각으로 옮긴다.
  USB 지연은 늦어지기만 하므로 (도착 − 카메라 시각) 의 최솟값을 오프셋으로 쓴다. librealsense 의 global time 은
  1초마다 환산식을 바꿔 프레임 간격이 휜다 (실측 2026-11-30: 33.3ms 가 26.5~39.1ms) → 쓰지 않는다.
- spread · plan: 4대 셔터 시점이 한 프레임 주기 안에서 얼마나 벌어졌는지, 어느 카메라를 다시 켜야 하는지.
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Dict, List, Optional, Tuple

WRAP_MS = 2 ** 32 / 1000.0     # 카메라 시각은 32비트 µs → 약 71.6분마다 0 으로 돌아간다
WINDOW = 300                   # 오프셋을 정하는 최근 프레임 수 (30fps 10초)
MIN_FRAMES = 60                # 이만큼 모이기 전에는 값을 쓰지 않는다 (30fps 2초)
RECENT = 30                    # '지금 간격' 을 재는 최근 프레임 수 (30fps 1초)
STEADY_MS = 0.1                # 최근 간격이 4대 가운데 값과 이만큼 넘게 다르면 아직 불안정 (정상 차이는 0.001ms 수준)


class CameraClock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """카메라를 다시 열었을 때. 이전 프레임과 이어지지 않는다."""
        with self._lock:
            self._rows: deque = deque(maxlen=WINDOW)
            self._raw: Optional[float] = None
            self._wraps = 0
            self.error = ""
            self.dups = 0

    def add(self, number: int, device_ms: float, arrival_ms: float) -> Optional[float]:
        """프레임 하나. 이어지는(되감김을 편) 카메라 시각 ms 를 돌려준다. 번호가 되돌아가면 처음부터 다시 모은다.
        같은 번호가 한 번 더 오면 무시한다 (실측 2026-12-02: SDK 가 같은 컬러 프레임을 다시 넘겨준다)."""
        with self._lock:
            if self._rows and number == self._rows[-1][0]:
                self.dups += 1
                return self._rows[-1][1]
            if self._rows and number < self._rows[-1][0]:
                self._rows.clear(); self._raw = None; self._wraps = 0
                self.error = f"프레임 번호가 되돌아감 ({number})"
            if self._raw is not None and device_ms < self._raw - WRAP_MS / 2:
                self._wraps += 1
            self._raw = device_ms
            dev = device_ms + self._wraps * WRAP_MS
            self._rows.append((number, dev, arrival_ms))
            return dev

    def ready(self) -> bool:
        with self._lock:
            return len(self._rows) >= MIN_FRAMES

    def offset(self) -> Optional[float]:
        """PC 시각 − 카메라 시각 (ms). 아직 모자라면 None."""
        with self._lock:
            if len(self._rows) < MIN_FRAMES:
                return None
            return min(a - d for _, d, a in self._rows)

    def period(self) -> Optional[float]:
        """실제 프레임 간격 (ms) — 카메라 시각 기준."""
        with self._lock:
            if len(self._rows) < MIN_FRAMES:
                return None
            (n0, d0, _), (n1, d1, _) = self._rows[0], self._rows[-1]
            return (d1 - d0) / (n1 - n0)

    def recent_period(self, frames: int = RECENT) -> Optional[float]:
        """최근 frames 장의 프레임 간격 (ms, 카메라 시각 기준). 모자라면 None."""
        with self._lock:
            if len(self._rows) < frames:
                return None
            (n0, d0, _), (n1, d1, _) = self._rows[-frames], self._rows[-1]
            return (d1 - d0) / (n1 - n0)

    def last(self) -> Optional[Tuple[int, float, float]]:
        """(마지막 프레임 번호, 그 프레임의 PC 시각 ms, 실제 프레임 간격 ms)."""
        off, per = self.offset(), self.period()
        with self._lock:
            if off is None or per is None or not self._rows:
                return None
            n, d, _ = self._rows[-1]
            return n, d + off, per


def phases(clocks: Dict[str, CameraClock]) -> Optional[Tuple[Dict[str, float], float]]:
    """카메라별 셔터 위상 (ms, 0 ≤ 위상 < 주기) 과 주기. 하나라도 준비되지 않았으면 None."""
    last = {k: c.last() for k, c in clocks.items()}
    if not last or any(v is None for v in last.values()):
        return None
    per = sum(v[2] for v in last.values()) / len(last)
    ref = max(v[1] for v in last.values())       # epoch 값을 그대로 나누면 주기 오차가 커지므로 최근 시각을 기준으로
    return {k: (v[1] - ref) % per for k, v in last.items()}, per


NOMINAL_TOL_MS = 0.3           # 설정 fps 의 간격(30fps = 33.33ms)과 이만큼 안이면 정상 속도 후보 (수정 발진기 오차는 0.02ms 수준)


def unstable(clocks: Dict[str, CameraClock], tol: float = STEADY_MS, nominal: Optional[float] = None) -> List[str]:
    """최근 간격이 정상이 아닌 카메라 (아직 1초 분량이 안 모인 카메라 포함).
    실측 2026-12-02 ep_035955: 셔터 맞추기로 다시 켠 카메라가 약 20초 동안 34.44ms 간격 (정상 33.35ms) 으로 돌았다.
    그동안 잰 시차는 순간값일 뿐 → 녹화 중 한 장마다 1.1ms 씩 벌어져 176ms 까지 어긋났다.
    nominal (설정 fps 의 간격 ms) 이 있으면 그 근처 카메라들만 기준으로 삼는다 — 4대 중 2대가 느리면 가운데 값이 두 무리
    사이에 떨어져 정상 카메라까지 불안정으로 보였다 (실측 2026-12-02 15:52: 정상 2대를 다시 켬)."""
    per = {k: c.recent_period() for k, c in clocks.items()}
    ok = sorted(v for v in per.values() if v is not None and (nominal is None or abs(v - nominal) <= NOMINAL_TOL_MS))
    if not ok:
        return list(per)
    mid = ok[len(ok) // 2] if len(ok) % 2 else (ok[len(ok) // 2 - 1] + ok[len(ok) // 2]) / 2
    return [k for k, v in per.items() if v is None or abs(v - mid) > tol]


def arc(values: List[float], period: float) -> float:
    """원 위의 점들을 모두 덮는 가장 짧은 호의 길이 = 4대 셔터 시차 (ms)."""
    s = sorted(v % period for v in values)
    gaps = [b - a for a, b in zip(s, s[1:])] + [s[0] + period - s[-1]]
    return period - max(gaps)


def spread(clocks: Dict[str, CameraClock]) -> Optional[float]:
    p = phases(clocks)
    return None if p is None else arc(list(p[0].values()), p[1])


def plan(values: Dict[str, float], period: float, target: float) -> List[str]:
    """시차를 target 안으로 줄이려고 다시 켤 카메라. 가장 많이 모인 카메라들은 그대로 둔다."""
    best: Tuple[int, float, List[str]] = (0, 0.0, [])
    for base in values.values():
        d = {k: (v - base) % period for k, v in values.items()}
        keep = [k for k, x in d.items() if x <= target]
        width = max(d[k] for k in keep)
        if (len(keep), -width) > (best[0], -best[1]):
            best = (len(keep), width, keep)
    return [k for k in values if k not in best[2]]
