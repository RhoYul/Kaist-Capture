"""depth → 컬러 정렬을 카메라별 별도 프로세스에서 한다 (2026-12-02).

같은 프로세스에서 정렬하면 rs.align.process (장당 5~12ms) 가 파이썬 GIL 을 붙잡는다. 4대 × 30fps 면 카메라 받기 스레드가
차례를 기다리며 밀리고, 0.3초쯤 넘게 밀리면 SDK 가 컬러 프레임을 버린다 (실측 2026-12-02 진단 로그: 누락은 받기 지연이
0.28~0.43초인 순간에만 · depth 는 안 빠짐 · CPU 는 20~50%). 프로세스가 다르면 GIL 을 나눠 쓰지 않는다.

- 넘기는 것: 원본 depth 한 장 (공유 메모리). 돌려받는 것: 정렬된 depth 한 장. 컬러는 정렬해도 바뀌지 않으므로 넘기지 않는다.
- 정렬은 같은 SDK(rs.align)가 같은 보정값(depth · 컬러 내부 파라미터, depth→컬러 외부 파라미터, depth 단위)으로 한다.
  같은 결과인지는 녹화마다 처음 몇 장을 같은 프로세스 정렬과 비교한다 (warm._Recording).
- 이 파일은 서버 패키지를 불러오지 않고 단독으로 실행된다:  python align_proc.py <입력 공유메모리> <출력 공유메모리>
  첫 줄(stdin)로 보정값 JSON 을 받고 "R" 을 보낸 뒤, "F" 한 줄마다 정렬해 "K" (또는 "E 오류") 로 답한다. stdin 이 닫히면 끝난다.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from multiprocessing import shared_memory

import numpy as np

TIMEOUT_S = 2.0          # 한 장 정렬을 기다리는 최대 시간 (보통 5~10ms)


def calib_from(depth_vsp, color_vsp, depth_units: float) -> dict:
    """카메라 스트림 프로필 → 보정값 (JSON 으로 넘길 수 있는 값만). float32 값을 그대로 옮기므로 되돌리면 같은 값이 된다."""
    def intr(p):
        i = p.get_intrinsics()
        return dict(width=i.width, height=i.height, ppx=i.ppx, ppy=i.ppy, fx=i.fx, fy=i.fy, model=int(i.model),
                    coeffs=[float(c) for c in i.coeffs], fps=int(p.fps()))
    e = depth_vsp.get_extrinsics_to(color_vsp)
    return dict(depth=intr(depth_vsp), color=intr(color_vsp), rotation=[float(x) for x in e.rotation],
                translation=[float(x) for x in e.translation], depth_units=float(depth_units))


class AlignProcess:
    """카메라 1대 전용 정렬 프로세스. process() 는 한 번에 하나씩 (녹화 처리 스레드 하나가 부른다)."""

    def __init__(self, calib: dict, name: str = "") -> None:
        self.calib, self.name = calib, name
        d, c = calib["depth"], calib["color"]
        self._din_shape, self._dout_shape = (d["height"], d["width"]), (c["height"], c["width"])
        self._shm_in = shared_memory.SharedMemory(create=True, size=d["height"] * d["width"] * 2)
        self._shm_out = shared_memory.SharedMemory(create=True, size=c["height"] * c["width"] * 2)
        self._din = np.ndarray(self._din_shape, np.uint16, buffer=self._shm_in.buf)
        self._dout = np.ndarray(self._dout_shape, np.uint16, buffer=self._shm_out.buf)
        self._lock = threading.Lock()
        self._lines: "queue.Queue" = queue.Queue()
        self._ready = threading.Event()
        self.broken = ""
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen([sys.executable, "-I", "-X", "utf8", os.path.abspath(__file__), self._shm_in.name, self._shm_out.name],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=flags)
        self._proc.stdin.write((json.dumps(calib) + "\n").encode()); self._proc.stdin.flush()
        threading.Thread(target=self._read, daemon=True, name=f"align-read-{name}").start()

    def _read(self) -> None:
        for line in self._proc.stdout:
            if line.strip() == b"R":
                self._ready.set()
            else:
                self._lines.put(line)
        self.broken = self.broken or "정렬 프로세스가 끝남"
        self._lines.put(None)

    @property
    def ok(self) -> bool:
        return self._ready.is_set() and not self.broken

    def wait_ready(self, timeout: float = 10.0) -> bool:
        return self._ready.wait(timeout) and not self.broken

    def process(self, depth) -> "np.ndarray":
        """원본 depth (uint16 H×W) → 정렬된 depth (컬러 해상도 · 새 배열)."""
        with self._lock:
            if self.broken:
                raise RuntimeError(self.broken)
            if depth.shape != self._din_shape:
                raise ValueError(f"depth 크기 {depth.shape} ≠ {self._din_shape}")
            np.copyto(self._din, depth)
            try:
                self._proc.stdin.write(b"F\n"); self._proc.stdin.flush()
                line = self._lines.get(timeout=TIMEOUT_S)
            except queue.Empty:
                self.fail(f"정렬 응답 없음 ({TIMEOUT_S:g}초)"); raise RuntimeError(self.broken)
            except OSError as e:
                self.fail(f"정렬 프로세스에 보내지 못함: {e}"); raise RuntimeError(self.broken)
            if line is None or not line.startswith(b"K"):
                self.fail("정렬 실패: " + (line or b"").decode("utf-8", "replace").strip()[2:]); raise RuntimeError(self.broken)
            return self._dout.copy()

    def update(self, calib: dict) -> None:
        """보정값이 바뀌었다 (실측 2026-12-02: 카메라가 데워지며 SDK 가 컬러 fx · fy 를 0.2~0.5 px 고친다). 정렬 프로세스가 새 값으로 다시 준비한다."""
        with self._lock:
            if self.broken:
                raise RuntimeError(self.broken)
            d, c = calib["depth"], calib["color"]
            if (d["height"], d["width"]) != self._din_shape or (c["height"], c["width"]) != self._dout_shape:
                raise ValueError("해상도가 바뀜 — 정렬 프로세스를 다시 만들어야 함")
            try:
                self._proc.stdin.write(b"C " + json.dumps(calib).encode() + b"\n"); self._proc.stdin.flush()
                line = self._lines.get(timeout=TIMEOUT_S * 2)
            except queue.Empty:
                self.fail("보정값 바꾸기 응답 없음"); raise RuntimeError(self.broken)
            except OSError as e:
                self.fail(f"정렬 프로세스에 보내지 못함: {e}"); raise RuntimeError(self.broken)
            if line is None or not line.startswith(b"K"):
                self.fail("보정값 바꾸기 실패: " + (line or b"").decode("utf-8", "replace").strip()[2:]); raise RuntimeError(self.broken)
            self.calib = calib

    def fail(self, reason: str) -> None:
        """이 프로세스를 더 쓰지 않는다 (응답이 어긋났을 수 있으므로 끝낸다)."""
        self.broken = self.broken or reason
        try: self._proc.kill()
        except Exception: pass

    def close(self) -> None:
        self.broken = self.broken or "닫음"
        try:
            self._proc.stdin.close(); self._proc.wait(2)
        except Exception:
            try: self._proc.kill()
            except Exception: pass
        try: self._proc.stdout.close()
        except Exception: pass
        for s in (self._shm_in, self._shm_out):
            try: s.close(); s.unlink()
            except Exception: pass


# ── 정렬 프로세스 쪽 ──
def _serve(in_name: str, out_name: str) -> None:
    import pyrealsense2 as rs
    out = sys.stdout.buffer
    cal = json.loads(sys.stdin.buffer.readline())
    d, c = cal["depth"], cal["color"]

    def intr(x):
        i = rs.intrinsics(); i.width, i.height, i.ppx, i.ppy, i.fx, i.fy = x["width"], x["height"], x["ppx"], x["ppy"], x["fx"], x["fy"]
        i.model = rs.distortion(x["model"]); i.coeffs = x["coeffs"]; return i

    def stream(kind, fmt, bpp, uid, x):
        s = rs.video_stream(); s.type, s.index, s.uid, s.width, s.height, s.fps, s.bpp, s.fmt = kind, 0, uid, x["width"], x["height"], x["fps"], bpp, fmt
        s.intrinsics = intr(x); return s

    def build(cal):
        """보정값으로 가짜 카메라 · 묶음 만들기 · 정렬을 준비한다 (보정값이 바뀌면 새로 만든다)."""
        d, c = cal["depth"], cal["color"]
        dev = rs.software_device()
        ds, cs = dev.add_sensor("Depth"), dev.add_sensor("Color")
        dp = ds.add_video_stream(stream(rs.stream.depth, rs.format.z16, 2, 0, d))
        cp = cs.add_video_stream(stream(rs.stream.color, rs.format.bgr8, 3, 1, c))
        ds.add_read_only_option(rs.option.depth_units, cal["depth_units"])
        ext = rs.extrinsics(); ext.rotation = cal["rotation"]; ext.translation = cal["translation"]
        dp.register_extrinsics_to(cp, ext)
        qd, qc = rs.frame_queue(2, True), rs.frame_queue(2, True)
        ds.open(dp); cs.open(cp); ds.start(qd); cs.start(qc)
        # 동기화기(syncer)는 다음 프레임이 와야 묶음을 내보낸다 → 두 프레임을 바로 묶는다
        pair = {}
        pb = rs.processing_block(lambda f, src: src.frame_ready(src.allocate_composite_frame([f, pair["color"]])))
        q_out = rs.frame_queue(2, True); pb.start(q_out)
        return dict(dev=dev, ds=ds, cs=cs, dp=dp, cp=cp, qd=qd, qc=qc, pair=pair, pb=pb, q_out=q_out, align=rs.align(rs.stream.color), d=d, c=c)

    def close(k):
        for s in (k["ds"], k["cs"]):
            try: s.stop(); s.close()
            except Exception: pass

    k = build(cal)
    shm_in, shm_out = shared_memory.SharedMemory(name=in_name), shared_memory.SharedMemory(name=out_name)
    din = np.ndarray((d["height"], d["width"]), np.uint16, buffer=shm_in.buf)
    dout = np.ndarray((c["height"], c["width"]), np.uint16, buffer=shm_out.buf)
    depth = np.zeros_like(din); color = np.zeros((c["height"], c["width"], 3), np.uint8)   # 컬러 픽셀은 정렬 결과에 쓰이지 않는다
    n = 0

    def push(sensor, prof, arr, bpp, x):
        f = rs.software_video_frame(); f.pixels = arr; f.stride = x["width"] * bpp; f.bpp = bpp; f.frame_number = n
        f.timestamp = n * 1000.0 / max(1, x["fps"]); f.domain = rs.timestamp_domain.hardware_clock; f.profile = prof.as_video_stream_profile()
        sensor.on_video_frame(f)

    out.write(b"R\n"); out.flush()
    for line in sys.stdin.buffer:
        try:
            if line.startswith(b"C "):                   # 보정값 바꾸기
                new = build(json.loads(line[2:]))
                close(k); k = new
                out.write(b"K\n"); out.flush(); continue
            if line.strip() != b"F":
                break
            n += 1
            np.copyto(depth, din)
            push(k["ds"], k["dp"], depth, 2, k["d"]); push(k["cs"], k["cp"], color, 3, k["c"])
            df, cf = k["qd"].wait_for_frame(1000), k["qc"].wait_for_frame(1000)
            k["pair"]["color"] = cf
            k["pb"].invoke(df)
            fs = k["q_out"].wait_for_frame(1000).as_frameset()
            res = np.asanyarray(k["align"].process(fs).get_depth_frame().get_data())
            np.copyto(dout, res)
            out.write(b"K\n")
        except Exception as e:
            out.write(("E " + str(e).replace("\n", " ") + "\n").encode("utf-8", "replace"))
        out.flush()
    shm_in.close(); shm_out.close()


if __name__ == "__main__":
    _serve(sys.argv[1], sys.argv[2])
