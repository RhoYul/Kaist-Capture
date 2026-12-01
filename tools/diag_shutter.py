"""셔터 시점 진단 — 촬영 서버를 끈 뒤 실행한다. 녹화하지 않고, 설정 · 데이터를 바꾸지 않는다.

  python tools\\diag_shutter.py --config production-config\\capture.json --restarts 10 --minutes 10

1) 지금 4대 셔터 시차  2) 카메라를 한 대씩 다시 켤 때 시점이 바뀌는지 · 몇 초 걸리는지  3) 켜 둔 채로 얼마나 빨리 벌어지는지
결과는 화면과 logs\\diag-shutter-*.txt 에 남는다.
"""
import argparse, json, sys, time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from studio import shutter


def wrap(x, period):
    """−주기/2 ~ 주기/2 로."""
    return (x + period / 2) % period - period / 2


def slope_per_min(samples, period):
    """[(초, 위상 ms)] → 분당 이동 ms (주기를 넘어가면 이어 붙인다)."""
    if len(samples) < 2:
        return 0.0
    pts, acc = [samples[0]], samples[0][1]
    for (_, a), (t, b) in zip(samples, samples[1:]):
        acc += wrap(b - a, period); pts.append((t, acc))
    mt = sum(t for t, _ in pts) / len(pts); my = sum(y for _, y in pts) / len(pts)
    den = sum((t - mt) ** 2 for t, _ in pts)
    return 60.0 * sum((t - mt) * (y - my) for t, y in pts) / den if den else 0.0


def relative(clocks):
    """cam_1 기준 위상 (ms) 과 주기."""
    p = shutter.phases(clocks)
    if p is None:
        return None, None
    values, period = p
    base = values[next(iter(values))]
    return {k: wrap(v - base, period) for k, v in values.items()}, period


def run(cams, restarts, minutes, out, sleep=time.sleep, now=time.time):
    clocks = {k: c.clock for k, c in cams.items()}
    fmt = lambda d: " · ".join(f"{k} {v:+.1f}" for k, v in d.items())

    def ready(timeout=30):
        end = now() + timeout
        while not all(c.ready() for c in clocks.values()):
            if now() > end:
                raise RuntimeError("카메라 시각을 읽지 못함 — 연결 · RealSense 메타데이터 등록(Enable-RealSenseMetadata.ps1)을 확인하세요")
            sleep(0.1)

    ready()
    rel, period = relative(clocks)
    out(f"[1] 시차 {shutter.spread(clocks):.1f}ms · 프레임 간격 {period:.4f}ms · cam_1 기준 {fmt(rel)}")
    moves, secs, names = [], [], list(cams)
    for i in range(restarts):
        cam = cams[names[i % len(names)]]
        others = {k: v for k, v in clocks.items() if k != cam.camera_id}
        ref = next(iter(others))
        def phase():
            p = shutter.phases(clocks)
            return wrap(p[0][cam.camera_id] - p[0][ref], p[1])
        a, opened, t0 = phase(), cam.opened, now()
        cam.reopen()
        while cam.opened == opened:
            if now() - t0 > 60:
                raise RuntimeError(f"{cam.camera_id} 다시 켜기 실패")
            sleep(0.05)
        ready()
        took, b = now() - t0, phase()
        moves.append(abs(wrap(b - a, period))); secs.append(took)
        out(f"[2] {i + 1}/{restarts} {cam.camera_id} 다시 켬 {took:.1f}초 (측정 포함) · {ref} 기준 {a:+.1f} → {b:+.1f}ms (이동 {moves[-1]:.1f}) · 4대 시차 {shutter.spread(clocks):.1f}ms")
    drift, t0 = {k: [] for k in cams}, now()
    while now() - t0 < minutes * 60:
        sleep(30 if minutes >= 2 else 5)
        rel, period = relative(clocks)
        if rel is None:
            continue
        for k, v in rel.items():
            drift[k].append((now() - t0, v))
        out(f"[3] {(now() - t0) / 60:.1f}분 시차 {shutter.spread(clocks):.1f}ms · cam_1 기준 {fmt(rel)}")
    rate = {k: slope_per_min(v, period) for k, v in drift.items()}
    worst = max(rate.values()) - min(rate.values()) if rate else 0.0
    moved = sum(m > 3.0 for m in moves)
    out("── 요약 ──")
    if moves:
        out(f"다시 켜기 {len(moves)}번 중 시점이 3ms 넘게 바뀐 것 {moved}번 · 1회 평균 {sum(secs) / len(secs):.1f}초 · 최대 {max(secs):.1f}초")
    if minutes:
        out(f"벌어지는 속도 (분당, cam_1 기준) {fmt(rate)} · 가장 빠른 쌍 {worst:.2f}ms/분"
            + (f" → 10ms 로 맞춘 뒤 15ms 까지 약 {5.0 / worst:.0f}분" if worst > 0.01 else ""))
    return dict(moves=moves, seconds=secs, rate=rate, worst=worst, moved=moved)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "production-config" / "capture.json"))
    ap.add_argument("--restarts", type=int, default=10)
    ap.add_argument("--minutes", type=float, default=10)
    a = ap.parse_args(argv)
    from studio import warm
    from studio.vendor import realsense as rv
    cfg = json.loads(Path(a.config).read_text(encoding="utf-8-sig"))
    warm.configure(cfg.get("capture_width", 848), cfg.get("capture_height", 480), cfg.get("capture_fps", 30))
    warm.SDK_QUEUE = int(cfg.get("sdk_queue", 32)); warm.WHITE_BALANCE = "auto"; warm.FRAME_CLOCK = "counter"
    (ROOT / "logs").mkdir(exist_ok=True)
    log = ROOT / "logs" / f"diag-shutter-{datetime.now():%Y%m%d-%H%M%S}.txt"
    def out(m):
        print(m, flush=True)
        with log.open("a", encoding="utf-8") as f: f.write(m + "\n")
    serials = rv.discover_devices()
    if len(serials) != 4:
        out(f"카메라 {len(serials)}대 — 4대가 필요합니다. 촬영 서버가 켜져 있으면 먼저 끄세요"); return 2
    cams = {f"cam_{i + 1}": warm.WarmCamera(f"cam_{i + 1}", s) for i, s in enumerate(serials)}
    try:
        for c in cams.values():
            c.start(c.open())            # 하나씩 연다 (동시에 열면 장치가 멈출 수 있다)
        run(cams, a.restarts, a.minutes, out)
        return 0
    except Exception as e:
        out(f"실패: {e}"); return 1
    finally:
        for c in cams.values(): c.stop()
        for c in cams.values(): c.join(6.0)
        out(f"기록: {log}")


if __name__ == "__main__":
    sys.exit(main())
