"""정렬 프로세스 (studio.align_proc) — 같은 프로세스 정렬과 결과가 같은지 · 녹화 중 사용 · 고장 나면 되돌아가기 (장비 없이)."""
import tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from studio import align_proc, warm

W, H = 848, 480


def software_camera(depth_units=0.001, color_fx=429.12, color_fy=428.53):
    """D455 와 비슷한 보정값의 가짜 카메라 (컬러는 inverse brown conrady 왜곡). 같은 프로세스 정렬의 기준을 만든다."""
    import pyrealsense2 as rs
    dev = rs.software_device()
    def intr(fx, fy, ppx, ppy, model, coeffs):
        i = rs.intrinsics(); i.width, i.height, i.ppx, i.ppy, i.fx, i.fy = W, H, ppx, ppy, fx, fy; i.model = model; i.coeffs = coeffs; return i
    def vs(t, fmt, bpp, uid, ii):
        s = rs.video_stream(); s.type, s.index, s.uid, s.width, s.height, s.fps, s.bpp, s.fmt, s.intrinsics = t, 0, uid, W, H, 30, bpp, fmt, ii; return s
    ds, cs = dev.add_sensor("Depth"), dev.add_sensor("Color")
    dp = ds.add_video_stream(vs(rs.stream.depth, rs.format.z16, 2, 0, intr(421.37, 421.37, 423.81, 240.67, rs.distortion.brown_conrady, [0, 0, 0, 0, 0])))
    cp = cs.add_video_stream(vs(rs.stream.color, rs.format.bgr8, 3, 1, intr(color_fx, color_fy, 427.94, 246.31, rs.distortion.inverse_brown_conrady,
                                                                         [-0.0553, 0.0638, -0.00079, 0.00061, -0.0203])))
    ds.add_read_only_option(rs.option.depth_units, depth_units)
    ext = rs.extrinsics(); ext.rotation = [0.99998, -0.00512, 0.00297, 0.00513, 0.99998, -0.00271, -0.00296, 0.00272, 0.99999]
    ext.translation = [-0.05907, 0.00011, 0.00043]
    dp.register_extrinsics_to(cp, ext)
    qd, qc = rs.frame_queue(2, True), rs.frame_queue(2, True)
    ds.open(dp); cs.open(cp); ds.start(qd); cs.start(qc)
    pair = {}; pb = rs.processing_block(lambda f, src: src.frame_ready(src.allocate_composite_frame([f, pair["c"]])))
    qo = rs.frame_queue(2, True); pb.start(qo)
    state = dict(n=0, keep=None)
    def frameset(depth, color):
        state["n"] += 1; state["keep"] = (depth, color)
        for sensor, prof, arr, bpp in ((ds, dp, depth, 2), (cs, cp, color, 3)):
            f = rs.software_video_frame(); f.pixels = arr; f.stride = W * bpp; f.bpp = bpp; f.frame_number = state["n"]
            f.timestamp = state["n"] * 33.3; f.domain = rs.timestamp_domain.hardware_clock; f.profile = prof.as_video_stream_profile()
            sensor.on_video_frame(f)
        d, c = qd.wait_for_frame(1000), qc.wait_for_frame(1000); pair["c"] = c; pb.invoke(d)
        fs = qo.wait_for_frame(1000).as_frameset(); fs.keep(); return fs
    calib = align_proc.calib_from(dp.as_video_stream_profile(), cp.as_video_stream_profile(), depth_units)
    return frameset, rs.align(rs.stream.color), calib, (dev, ds, cs, pb)


def scene(n, rng):
    """실제와 비슷한 depth: 매끈한 면 · 경계 · 구멍(0) · 먼 곳."""
    yy, xx = np.mgrid[0:H, 0:W]
    d = 800 + 400 * np.sin(xx / 80.0 + n) + 250 * np.cos(yy / 60.0 - n)
    d[(xx - 400 - 10 * n) ** 2 + (yy - 240) ** 2 < 90 ** 2] = 450          # 가까운 물체 (가림 경계)
    d = d.astype(np.uint16); d[rng.random((H, W)) < 0.07] = 0; d[:, :20] = 9000
    return d, rng.integers(0, 255, (H, W, 3), dtype=np.uint8)


class SameResultTests(unittest.TestCase):
    def test_process_gives_exactly_the_in_process_result(self):
        frameset, align, calib, keep = software_camera(depth_units=0.0010000000474974513)
        ap = align_proc.AlignProcess(calib, "t")
        try:
            self.assertTrue(ap.wait_ready(20), ap.broken)
            rng = np.random.default_rng(7)
            for n in range(6):
                depth, color = scene(n, rng)
                ref = np.asanyarray(align.process(frameset(depth, color)).get_depth_frame().get_data())
                got = ap.process(depth)
                self.assertEqual(got.shape, (H, W)); self.assertGreater((ref > 0).mean(), 0.5)
                self.assertTrue(np.array_equal(got, ref), f"frame {n}: {int((got != ref).sum())} px differ")
        finally:
            ap.close()

    def test_follows_color_intrinsics_that_change_while_running(self):
        # 실측 2026-12-02: 카메라가 데워지며 컬러 fx · fy 가 0.2~0.5 px 바뀐다 (SDK 가 프레임마다 고친 값을 준다)
        _, _, cal_old, keep1 = software_camera()
        frameset, align, cal_new, keep2 = software_camera(color_fx=429.12 + 0.4654, color_fy=428.53 + 0.4638)
        ap = align_proc.AlignProcess(cal_old, "t")
        try:
            self.assertTrue(ap.wait_ready(20))
            depth, color = scene(1, np.random.default_rng(3))
            ref = np.asanyarray(align.process(frameset(depth, color)).get_depth_frame().get_data())
            self.assertFalse(np.array_equal(ap.process(depth), ref))           # 옛 값으로는 다르다
            ap.update(cal_new)
            self.assertEqual(ap.calib, cal_new)
            self.assertTrue(np.array_equal(ap.process(depth), ref))            # 새 값을 넘기면 같다
        finally:
            ap.close()

    def test_calibration_survives_json(self):
        import json
        _, _, calib, keep = software_camera()
        self.assertEqual(json.loads(json.dumps(calib)), calib)
        self.assertEqual(calib["color"]["model"], int(__import__("pyrealsense2").distortion.inverse_brown_conrady))

    def test_dead_process_is_reported_not_hung(self):
        _, _, calib, keep = software_camera()
        ap = align_proc.AlignProcess(calib, "t")
        try:
            self.assertTrue(ap.wait_ready(20))
            ap._proc.kill(); ap._proc.wait(5); time.sleep(0.2)
            t = time.time()
            with self.assertRaises(RuntimeError): ap.process(np.zeros((H, W), np.uint16))
            self.assertLess(time.time() - t, align_proc.TIMEOUT_S + 1); self.assertFalse(ap.ok)
        finally:
            ap.close()


# ── 녹화에서 쓰는 방식 (가짜 프레임 · 가짜 정렬기) ──
class _Img:
    def __init__(self, arr): self.arr = arr
    def get_data(self): return self.arr
    def get_timestamp(self): return 0.0
    def __bool__(self): return True

class _Frames:
    def __init__(self, n):
        self.c = _Img(np.full((48, 64, 3), n % 250, np.uint8)); self.d = _Img(np.full((48, 64), 500 + n, np.uint16))
    def keep(self): pass
    def get_color_frame(self): return self.c
    def get_depth_frame(self): return self.d

class _Shift:
    """같은 프로세스 정렬 흉내: depth 에 1000 을 더한다 (정렬된 결과가 원본과 다르다는 것을 보이려고)."""
    def __init__(self): self.calls = 0
    def process(self, f):
        self.calls += 1; g = _Frames(0); g.c = f.c; g.d = _Img(f.d.arr + 1000); return g

class _Remote:
    def __init__(self, delta=1000, error=None):
        self.delta, self.error, self.ok, self.calls, self.broken, self.calib, self.updates = delta, error, True, 0, "", {"color": {"fx": 1.0}}, []
    def process(self, depth):
        self.calls += 1
        if self.error: raise RuntimeError(self.error)
        return depth + self.delta
    def update(self, calib): self.updates.append(calib); self.calib = calib
    def fail(self, reason): self.ok, self.broken = False, reason

INTR = {"serial": "S1", "camera_name": "cam_1", "depth_scale": 0.001, "color_intrinsics": {}, "aligned_to": "color", "color_fps": 30, "depth_fps": 30}


class RecordingTests(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.TemporaryDirectory(); self.out = Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()

    def record(self, remote, n=12):
        with patch.object(warm.rv, "COLOR_W", 64), patch.object(warm.rv, "COLOR_H", 48):
            r = warm._Recording("S1", self.out, "cam_1", INTR, go_at=time.time() - 1, aligner=remote)
            align = _Shift()
            for i in range(n): r.offer(_Frames(i), align, np)
            r.close()
            end = time.time() + 10
            while not r.done and time.time() < end: time.sleep(0.01)
            r.rec._writer_thread.join(10)
        return r, align

    def depth(self, k): return np.load(self.out / "cam_1_depth" / f"frame_{k:06d}.npy")

    def test_uses_the_process_and_checks_the_first_frames(self):
        remote = _Remote()
        r, align = self.record(remote)
        self.assertFalse(r.rec._capture_error, r.rec._capture_error)
        self.assertEqual((remote.calls, align.calls), (12, warm.ALIGN_CHECK))     # 처음 몇 장만 같은 프로세스로도 정렬해 비교
        self.assertEqual((r.align_remote, r.align_inline, r.align_mismatch), (12, 0, 0))
        self.assertEqual(int(self.depth(5)[0, 0]), 1505)

    def test_different_result_switches_back_and_keeps_the_correct_frames(self):
        remote = _Remote(delta=999)
        r, align = self.record(remote)
        self.assertFalse(r.rec._capture_error)
        self.assertEqual(r.align_mismatch, 1); self.assertFalse(remote.ok); self.assertIn("다름", remote.broken)
        self.assertEqual([int(self.depth(k)[0, 0]) for k in range(12)], [1500 + k for k in range(12)])   # 전부 같은 프로세스 정렬 결과
        self.assertEqual(r.align_remote, 0)

    def test_broken_process_falls_back_without_losing_frames(self):
        remote = _Remote(error="응답 없음")
        r, align = self.record(remote)
        self.assertFalse(r.rec._capture_error)
        self.assertEqual(r.rec._out["frame_count"], 12); self.assertEqual(r.align_inline, 12); self.assertFalse(remote.ok)
        self.assertEqual(int(self.depth(11)[0, 0]), 1511)

    def test_new_intrinsics_of_a_frame_are_sent_before_aligning(self):
        remote = _Remote(); seq = iter([{"color": {"fx": 1.0}}] * 5 + [{"color": {"fx": 1.5}}] * 20)
        with patch.object(warm._Recording, "_frame_calib", lambda self, d, c: next(seq)):
            r, align = self.record(remote)
        self.assertFalse(r.rec._capture_error)
        self.assertEqual(remote.updates, [{"color": {"fx": 1.5}}]); self.assertEqual(r.align_updates, 1)
        self.assertEqual((r.align_remote, r.align_mismatch), (12, 0))

    def test_without_process_nothing_changes(self):
        r, align = self.record(None)
        self.assertEqual((align.calls, r.align_inline, r.align_remote), (12, 12, 0))


if __name__ == "__main__":
    unittest.main()
