"""4대 시차 검사 (촬영 QC 에 더하는 항목). 원본 QC(vendor/capture_qc.py) 는 바꾸지 않는다.

새 CSV(frame_number · is_copy 열)가 있는 에피소드만 검사한다. 예전 CSV 는 손대지 않는다.
검수 플랫폼(Kaist sync_mapping.counter_mapping)과 같은 기준: 묶음마다 4대 중 가장 늦은 시각 − 가장 이른 시각 ≤ 15ms.
"""
from __future__ import annotations

import csv
from bisect import bisect_left
from pathlib import Path
from typing import Optional

LIMIT_MS = 15.0
COLUMNS = ("frame_number", "is_copy")


def check(folder, limit_ms: float = LIMIT_MS) -> Optional[dict]:
    """QC 항목 하나 (name · label · status · detail). 새 CSV 가 아니면 None."""
    cams, times, lost, copies = [f"cam_{i}" for i in range(1, 5)], {}, {}, {}
    for cam in cams:
        path = Path(folder) / f"{cam}_timestamps.csv"
        if not path.is_file():
            return None
        with path.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        if not rows or not all(c in rows[0] for c in COLUMNS):
            return None
        real = [(float(r["hw_timestamp_ms"]), int(r["frame_number"])) for r in rows if r["is_copy"] == "0"]
        if len(real) < 2 or any(b[1] <= a[1] for a, b in zip(real, real[1:])):
            return _item("FAIL", f"{cam}: 프레임 번호가 이어지지 않음")
        times[cam] = [t for t, _ in real]
        lost[cam] = real[-1][1] - real[0][1] + 1 - len(real)
        copies[cam] = len(rows) - len(real)
    period = (times["cam_1"][-1] - times["cam_1"][0]) / (len(times["cam_1"]) - 1 + lost["cam_1"])
    lo, hi = max(t[0] for t in times.values()), min(t[-1] for t in times.values())
    spreads, missing = [], 0
    for t in times["cam_1"]:
        if not lo - 1e-6 <= t <= hi + 1e-6:
            continue
        pick = [_nearest(times[c], t) for c in cams]
        if max(abs(x - t) for x in pick) > period / 2:
            missing += 1
        else:
            spreads.append(max(pick) - min(pick))
    if not spreads:
        return _item("FAIL", "4대가 함께 찍은 구간이 없음")
    over = sum(s > limit_ms + 1e-6 for s in spreads)
    each = lambda d: " ".join(f"{c}:{n}" for c, n in d.items())
    detail = (f"4대 시차 max {max(spreads):.1f}ms  limit {limit_ms:g}ms  over {over}/{len(spreads)}  "
              f"lost {each(lost)}  copies {each(copies)}  missing sets {missing}")
    status = "FAIL" if over else ("WARN" if any(lost.values()) or missing else "PASS")
    return _item(status, detail)


def _nearest(ts, t):
    i = bisect_left(ts, t)
    return min(ts[max(0, i - 1):i + 1], key=lambda x: abs(x - t))


def _item(status, detail):
    tips = {"FAIL": "4대 셔터 시차가 기준을 넘었습니다. 셔터를 다시 맞춘 뒤 재촬영하세요.",
            "WARN": "받지 못한 프레임이 있습니다. USB 연결과 부하를 확인하세요."}
    return dict(name="sync_15ms", label="4대 시차 15ms", status=status, detail=detail, gates="3D recon",
                recommendation=tips.get(status, ""))


def apply(folder, result: dict, limit_ms: float = LIMIT_MS) -> dict:
    """원본 QC 결과에 시차 항목을 더한다. 종합 판정은 더 나쁜 쪽."""
    if not result.get("ok"):
        return result
    try:
        item = check(folder, limit_ms)
    except (OSError, ValueError, KeyError, TypeError) as e:
        item = _item("FAIL", f"시각 파일을 읽지 못함: {e}")
    if item is None:
        return result
    order = {"PASS": 0, "SKIP": 0, "WARN": 1, "FAIL": 2}
    out = dict(result, checks=list(result.get("checks") or []) + [item])
    if order[item["status"]] > order.get(str(result.get("overall")), 2):
        out["overall"] = item["status"]
    return out
