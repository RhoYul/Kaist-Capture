"""카메라 프레임 번호 방식 · 셔터 시차 · 15ms QC (장비 없이)."""
import csv, importlib.util, json, random, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
import cv2, numpy as np
from studio import shutter, sync_qc, warm

ROOT = Path(__file__).resolve().parents[1]
P = 33.349                      # 11-30 에피소드에서 잰 실제 프레임 간격
INTR = {"serial": "S1", "camera_name": "cam_1", "depth_scale": 0.001, "color_intrinsics": {}, "aligned_to": "color", "color_fps": 30, "depth_fps": 30}


class _Img:
    def __init__(self, arr, ts=0.0): self.arr, self.ts = arr, ts
    def get_data(self): return self.arr
    def get_timestamp(self): return self.ts
    def __bool__(self): return True

class _Frames:
    def __init__(self, n):
        self.c = _Img(np.full((48, 64, 3), n % 250, np.uint8)); self.d = _Img(np.full((48, 64), 500 + n, np.uint16))
    def keep(self): pass
    def get_color_frame(self): return self.c
    def get_depth_frame(self): return self.d

class _Align:
    def process(self, f): return f


class ClockTests(unittest.TestCase):
    def test_offset_uses_the_fastest_arrival_and_ignores_usb_delay(self):
        rnd, c = random.Random(1), shutter.CameraClock()
        for n in range(200):
            c.add(5000 + n, 1000 + n * P, 1.7e12 + 1000 + n * P + 4 + (rnd.random() * 150 if n % 3 else 0))
        self.assertAlmostEqual(c.offset(), 1.7e12 + 4, delta=0.01)
        self.assertAlmostEqual(c.period(), P, places=3)

    def test_32bit_wrap_is_continuous(self):
        c, start = shutter.CameraClock(), shutter.WRAP_MS - 50 * P
        dev = [c.add(n, (start + n * P) % shutter.WRAP_MS, 1e12 + n * P) for n in range(100)]
        self.assertTrue(all(abs(b - a - P) < 1e-6 for a, b in zip(dev, dev[1:])))

    def test_counter_going_back_starts_over(self):
        c = shutter.CameraClock()
        for n in range(80): c.add(n, n * P, 1e12 + n * P)
        self.assertTrue(c.ready())
        c.add(3, 0, 1e12 + 90 * P)
        self.assertFalse(c.ready()); self.assertIsNone(c.offset()); self.assertIn("되돌아감", c.error)

    def test_same_frame_delivered_twice_is_ignored(self):
        # 실측 2026-12-02: SDK 가 같은 컬러 프레임(같은 번호)을 한 번 더 넘겨준다 → 시계를 비우면 안 된다
        c = shutter.CameraClock()
        for n in range(80): c.add(n, n * P, 1e12 + n * P)
        off = c.offset()
        self.assertAlmostEqual(c.add(79, 79 * P, 1e12 + 80 * P), 79 * P, places=6)
        self.assertTrue(c.ready()); self.assertEqual(c.offset(), off); self.assertEqual((c.error, c.dups), ("", 1))
        c.add(80, 80 * P, 1e12 + 80 * P); self.assertEqual(len(c._rows), 81)   # 중복은 쌓이지 않았다


class PhaseTests(unittest.TestCase):
    def clocks(self, ph, per=None):
        out = {}
        for i, (k, v) in enumerate(ph.items()):
            c, p = shutter.CameraClock(), (per or {}).get(k, P)
            for n in range(120): c.add(1000 * i + n, 77 * i + n * p, 1.796e12 + v + n * p + 5)
            out[k] = c
        return out

    def test_spread_of_the_measured_episode(self):
        ph = {"cam_1": 24.3, "cam_2": 29.7, "cam_3": 36.3, "cam_4": 16.6}
        self.assertAlmostEqual(shutter.spread(self.clocks(ph)), 19.7, delta=0.05)

    def test_epoch_size_and_small_period_differences_do_not_matter(self):
        ph = {"cam_1": 0, "cam_2": 4, "cam_3": 9, "cam_4": 2}
        per = {"cam_1": 33.3488, "cam_2": 33.3481, "cam_3": 33.3485, "cam_4": 33.3504}
        self.assertAlmostEqual(shutter.spread(self.clocks(ph, per)), 9, delta=0.4)

    def test_arc_wraps_around_the_period(self):
        self.assertAlmostEqual(shutter.arc([1, 32.5, 0], 33.3), 1.8, places=6)

    def test_plan_keeps_the_largest_group(self):
        self.assertEqual(shutter.plan({"cam_1": 24.3, "cam_2": 29.7, "cam_3": 36.3 - P, "cam_4": 16.6}, P, 12.5), ["cam_4"])
        self.assertEqual(shutter.plan({"cam_1": 0, "cam_2": 4, "cam_3": 9, "cam_4": 2}, P, 10), [])

    def test_camera_running_slow_after_restart_is_unstable(self):
        # 실측 2026-12-02 ep_035955: cam_2 를 다시 켠 뒤 약 20초 동안 34.44ms 간격 (정상 33.35ms)
        clocks = self.clocks({"cam_1": 0, "cam_2": 4, "cam_3": 2, "cam_4": 1}, per={"cam_2": 34.44})
        self.assertEqual(shutter.unstable(clocks), ["cam_2"])
        self.assertEqual(shutter.unstable(self.clocks({"cam_1": 0, "cam_2": 4, "cam_3": 2, "cam_4": 1})), [])
        c = shutter.CameraClock()                    # 느리다가 정상으로 돌아오면 최근 간격만 본다
        for n in range(100): c.add(n, n * 34.44, 1e12 + n * 34.44)
        for n in range(100, 140): c.add(n, 100 * 34.44 + (n - 100) * P, 1e12 + 100 * 34.44 + (n - 100) * P)
        self.assertAlmostEqual(c.recent_period(), P, places=6)

    def test_too_few_frames_is_unstable(self):
        c = shutter.CameraClock()
        for n in range(10): c.add(n, n * P, 1e12 + n * P)
        self.assertIsNone(c.recent_period()); self.assertEqual(shutter.unstable({"cam_1": c}), ["cam_1"])

    def test_not_ready_is_none(self):
        self.assertIsNone(shutter.spread({"cam_1": shutter.CameraClock()})); self.assertIsNone(shutter.spread({}))


def clock_for(phase, start):
    c = shutter.CameraClock()
    for n in range(100): c.add(start + n, 500 + n * P, 1000 * time.time() - 4000 + phase + n * P)
    return c


class RecordingTests(unittest.TestCase):
    def setUp(self): self.tmp = tempfile.TemporaryDirectory(); self.out = Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()

    def record(self, total=40, lost=None, jitter=0.0, phases=(0, 4, 9, 2), bad=None, dup=()):
        """4대 동시 녹화. 카메라마다 프레임 번호 시작 · 카메라 시계 기준이 다르다."""
        grid = warm._Grid(30, 4, total); t0 = time.time() + 1; recs = {}; rnd = random.Random(2)
        with patch.object(warm.rv, "COLOR_W", 64), patch.object(warm.rv, "COLOR_H", 48), patch.object(warm, "_arrival", lambda f, now: f.at):
            for i in range(4):
                cam = f"cam_{i + 1}"; clock = shutter.CameraClock(); dev0 = 1e5 * (i + 1); start = 7000 * (i + 1); rows = []
                arrive = 0.0
                for n in range(100 + total + 8):
                    arrive = max(arrive, t0 * 1000 + phases[i] + (n - 100) * P + (rnd.random() * jitter if n % 4 == 0 else 0))   # USB 는 순서대로 온다
                    dev = clock.add(start + n, dev0 + n * P, arrive); rows.append((start + n, dev, arrive / 1000))
                r = warm._Recording("S", self.out, cam, INTR, go_at=0, grid=grid, clock=clock); recs[cam] = r
                def feed(r=r, rows=rows, cam=cam):
                    for j, (num, dev, at) in enumerate(rows[100:]):
                        if j in (lost or {}).get(cam, ()): continue
                        stamp = (num - 50, dev) if bad == (cam, j) else (num, dev)
                        f = _Frames(j); f.at = at
                        r.offer(f, _Align(), np, stamp)
                        if (cam, j) in dup:                  # 같은 프레임이 한 번 더 온다
                            f = _Frames(j); f.at = at
                            r.offer(f, _Align(), np, stamp)
                threading.Thread(target=feed, daemon=True).start()
            end = time.time() + 20
            while not all(r.done for r in recs.values()) and time.time() < end:
                time.sleep(0.02)
                for r in recs.values():
                    if r.accepted >= total and not r.closing: r.close()
            for r in recs.values():
                if not r.closing: r.close()
            for r in recs.values(): r.rec._writer_thread.join(20)
        return recs

    def rows(self, cam):
        with (self.out / f"{cam}_timestamps.csv").open() as f: return list(csv.DictReader(f))

    def test_no_frame_is_thrown_away_and_csv_has_the_new_columns(self):
        recs = self.record(jitter=120)          # 도착이 심하게 흔들려도
        for cam, r in recs.items():
            self.assertFalse(r.rec._capture_error, r.rec._capture_error)
            r.extend_csv(); rows = self.rows(cam)
            self.assertEqual(list(rows[0]), ["frame_idx", "hw_timestamp_ms", "host_time_s", "frame_number", "is_copy"])
            self.assertEqual([int(x["frame_idx"]) for x in rows], list(range(40)))
            nums = [int(x["frame_number"]) for x in rows]
            self.assertEqual(nums, list(range(nums[0], nums[0] + 40)))      # 연속 · 버린 것 없음
            self.assertEqual((r.filled, r.missing), (0, 0))
            t = [float(x["hw_timestamp_ms"]) for x in rows]
            self.assertTrue(all(abs(b - a - P) < 0.01 for a, b in zip(t, t[1:])))   # 시각이 고르다
        self.assertEqual(sync_qc.check(self.out)["status"], "PASS")

    def test_really_lost_frames_are_marked_as_copies(self):
        recs = self.record(lost={"cam_3": {10, 20, 21}})
        for r in recs.values(): r.extend_csv()
        rows = self.rows("cam_3")
        self.assertEqual(len(rows), 40); self.assertEqual(sum(x["is_copy"] == "1" for x in rows), 3)
        self.assertEqual((recs["cam_3"].filled, recs["cam_3"].missing), (3, 3))
        self.assertEqual(sum(x["is_copy"] == "1" for x in self.rows("cam_1")), 0)
        item = sync_qc.check(self.out); self.assertEqual(item["status"], "WARN"); self.assertIn("cam_3:3", item["detail"])
        cap = cv2.VideoCapture(str(self.out / "cam_3.mp4")); self.assertEqual(int(cap.get(cv2.CAP_PROP_FRAME_COUNT)), 40); cap.release()

    def test_wide_shutter_fails_the_qc(self):
        for r in self.record(phases=(0, 4, 16, 2)).values(): r.extend_csv()
        self.assertEqual(sync_qc.check(self.out)["status"], "FAIL")

    def test_counter_reset_and_missing_metadata_stop_the_recording(self):
        self.assertIn("되돌아감", self.record(bad=("cam_2", 15))["cam_2"].rec._capture_error)
        with patch.object(warm.rv, "COLOR_W", 64), patch.object(warm.rv, "COLOR_H", 48):
            r = warm._Recording("S", self.out, "cam_1", INTR, go_at=0, grid=warm._Grid(30, 1, 5), clock=clock_for(0, 1))
            r.offer(_Frames(0), _Align(), np, None); r.close()
            end = time.time() + 5
            while not r.done and time.time() < end: time.sleep(0.01)
            r.rec._writer_thread.join(5)
        self.assertIn("메타데이터", r.rec._capture_error)

    def test_same_frame_twice_is_skipped_not_an_error(self):
        recs = self.record(dup={("cam_2", 15), ("cam_4", 0), ("cam_4", 30)})
        for cam, r in recs.items():
            self.assertFalse(r.rec._capture_error, r.rec._capture_error)
            r.extend_csv(); rows = self.rows(cam)
            nums = [int(x["frame_number"]) for x in rows]
            self.assertEqual(nums, list(range(nums[0], nums[0] + 40)))      # 중복 없이 연속
            self.assertEqual((r.filled, r.missing), (0, 0))
        self.assertEqual((recs["cam_1"].dups, recs["cam_2"].dups, recs["cam_4"].dups), (0, 1, 2))
        self.assertEqual(sync_qc.check(self.out)["status"], "PASS")

    def test_frameset_without_color_is_skipped(self):
        with patch.object(warm.rv, "COLOR_W", 64), patch.object(warm.rv, "COLOR_H", 48):
            r = warm._Recording("S", self.out, "cam_1", INTR, go_at=0, grid=warm._Grid(30, 1, 5), clock=clock_for(0, 1))
            r.offer(_Frames(0), _Align(), np, False); r.close()
            end = time.time() + 5
            while not r.done and time.time() < end: time.sleep(0.01)
            r.rec._writer_thread.join(5)
        self.assertFalse(r.rec._capture_error)


class StopTests(unittest.TestCase):
    def test_counter_recordings_wait_for_late_last_frames(self):
        for clock, extra in ((None, 0.0), (shutter.CameraClock(), warm.TAIL_WAIT_S)):
            s = warm.WarmSession.__new__(warm.WarmSession)
            r = type("R", (), dict(first_at=100.0, stop_at=None, clock=clock))(); s._recordings = {"cam_1": r}
            self.assertAlmostEqual(s.schedule_stop(10), 110 + 1 / 30 + extra, places=6)


class QcTests(unittest.TestCase):
    def write(self, d, phases=(0, 4, 9, 2), header=True, frames=60):
        for i, ph in enumerate(phases):
            rows = [f"{n},{1.796e12 + ph + n * P:.3f},{1.796e9 + n * P / 1000:.6f}" + (f",{100 + n},0" if header else "") for n in range(frames)]
            (Path(d) / f"cam_{i + 1}_timestamps.csv").write_text("frame_idx,hw_timestamp_ms,host_time_s" + (",frame_number,is_copy" if header else "") + "\n" + "\n".join(rows) + "\n")

    def test_gate_is_added_and_overall_gets_worse_only(self):
        base = dict(ok=True, overall="WARN", checks=[dict(name="sync", status="PASS")])
        with tempfile.TemporaryDirectory() as d:
            self.write(d)
            r = sync_qc.apply(d, base); self.assertEqual((r["overall"], r["checks"][-1]["status"]), ("WARN", "PASS"))
            self.write(d, phases=(0, 4, 15.3, 2))
            r = sync_qc.apply(d, base); self.assertEqual((r["overall"], r["checks"][-1]["name"]), ("FAIL", "sync_15ms"))
            self.assertEqual(len(base["checks"]), 1)

    def test_old_csv_and_failed_qc_are_untouched(self):
        base = dict(ok=True, overall="PASS", checks=[])
        with tempfile.TemporaryDirectory() as d:
            self.write(d, header=False); self.assertIs(sync_qc.apply(d, base), base)
            bad = dict(ok=False, error="x"); self.assertIs(sync_qc.apply(d, bad), bad)

    def test_limit_is_between_all_cameras(self):
        with tempfile.TemporaryDirectory() as d:
            self.write(d, phases=(8, 0, 16, 8)); self.assertEqual(sync_qc.check(d)["status"], "FAIL")
            self.write(d, phases=(0, 14.9, 3, 5)); self.assertEqual(sync_qc.check(d)["status"], "PASS")


class _FakeCam:
    """다시 켤 때마다 셔터 시점이 바뀌는 카메라."""
    def __init__(self, cid, ph, rnd, stuck=False):
        self.camera_id, self.ph, self.rnd, self.stuck, self.opened, self.clock = cid, ph, rnd, stuck, 1, shutter.CameraClock(); self.fill()
    def fill(self):
        self.clock.reset()
        for n in range(90): self.clock.add(n, n * P, 1.796e12 + self.ph + n * P + 3)
    def reopen(self):
        if not self.stuck: self.ph = self.rnd.random() * P
        self.fill(); self.opened += 1
    def describe(self):
        p = self.clock.recent_period(); return f"{self.camera_id}(간격 {p:.2f}ms)" if p else f"{self.camera_id}(간격 ?)"


class AlignTests(unittest.TestCase):
    def service(self, ph, **kw):
        s = warm.WarmCameraService.__new__(warm.WarmCameraService); rnd = random.Random(5)
        s._cameras = {f"cam_{i + 1}": _FakeCam(f"cam_{i + 1}", v, rnd, **kw) for i, v in enumerate(ph)}
        return s

    def test_aligned_within_the_target_by_reopening_only_outliers(self):
        s = self.service((24.3, 29.7, 3.0, 16.6)); r = s.align_shutter(10.0, 30)
        self.assertTrue(r["ok"], r); self.assertLessEqual(s.shutter_spread(), 10.0); self.assertGreater(r["tries"], 0)

    def test_already_aligned_does_nothing(self):
        s = self.service((0, 4, 9, 2)); r = s.align_shutter(10.0, 10)
        self.assertEqual((r["ok"], r["tries"], [c.opened for c in s._cameras.values()]), (True, 0, [1, 1, 1, 1]))

    def test_waits_until_a_restarted_camera_runs_at_normal_speed(self):
        s = self.service((24.3, 29.7, 3.0, 16.6))
        slow = {}                                     # 다시 켠 카메라는 처음 두 번 채울 때까지 느리게 돈다
        for cam in s._cameras.values():
            orig_fill, orig_reopen = cam.fill, cam.reopen
            def fill(cam=cam, orig=orig_fill):
                if slow.get(cam.camera_id, 0) > 0:
                    slow[cam.camera_id] -= 1; cam.clock.reset()
                    for n in range(90): cam.clock.add(n, n * 34.44, 1.796e12 + cam.ph + n * 34.44 + 3)
                else:
                    orig()
            def reopen(cam=cam, orig=orig_reopen):
                slow[cam.camera_id] = 2; orig()
            cam.fill, cam.reopen = fill, reopen
        checks = []
        real = shutter.unstable
        def spy(clocks, *a, **k):
            r = real(clocks, *a, **k); checks.append(r)
            if r:
                for c in s._cameras.values():
                    if c.camera_id in r: c.fill()       # 시간이 지나면 다시 채워진다 (여기서는 확인할 때마다)
            return r
        with patch.object(shutter, "unstable", spy), patch.object(warm.time, "sleep", lambda x: None):
            r = s.align_shutter(10.0, 30)
        self.assertTrue(r["ok"], r)
        self.assertTrue(any(checks), "느린 카메라를 확인하지 않았다")
        self.assertEqual(shutter.unstable({k: c.clock for k, c in s._cameras.items()}), [])

    def slow_until_reopened(self, s, cid):
        """cid 카메라는 다시 켜기 전까지 계속 초당 29장 (34.44ms) 으로 돈다 (2026-12-02 실측: 다시 켜지 않은 카메라에서도 생김)."""
        cam = s._cameras[cid]
        cam.clock.reset()
        for n in range(90): cam.clock.add(n, n * 34.44, 1.796e12 + cam.ph + n * 34.44 + 3)
        cam.describe = lambda: f"{cid}(간격 {cam.clock.recent_period():.2f}ms)"
        return cam

    def test_camera_that_stays_slow_is_reopened_without_long_wait(self):
        s = self.service((0, 4, 9, 2)); cam = self.slow_until_reopened(s, "cam_3")
        said = []
        with patch.object(warm, "SLOW_WAIT_S", 0.05):
            t = time.time(); r = s.align_shutter(10.0, 30, log=said.append)
        self.assertLess(time.time() - t, 5)
        self.assertGreaterEqual(cam.opened, 2)                                   # 느린 카메라를 다시 켰다
        self.assertTrue(r["ok"], r); self.assertEqual(shutter.unstable({k: c.clock for k, c in s._cameras.items()}), [])
        self.assertIn("cam_3 느리게 돎", said[0]); self.assertIn("34.44ms", said[0]); self.assertIn("cam_1(간격", said[0])   # 4대 상태를 같이 남긴다

    def test_two_slow_two_normal_reopens_only_the_slow_ones(self):
        # 실측 2026-12-02 15:52: cam_2 · cam_3 이 29.03fps, cam_1 · cam_4 정상 → 가운데 값 기준으로는 4대 모두 불안정으로 보여 정상 카메라를 다시 켰다
        s = self.service((0, 4, 9, 2)); a = self.slow_until_reopened(s, "cam_2"); b = self.slow_until_reopened(s, "cam_3")
        self.assertEqual(sorted(s.unstable_cameras()), ["cam_2", "cam_3"])
        with patch.object(warm, "SLOW_WAIT_S", 0.05):
            r = s.align_shutter(10.0, 30, log=lambda m: None)
        self.assertTrue(r["ok"], r); self.assertGreaterEqual(a.opened, 2); self.assertGreaterEqual(b.opened, 2)
        self.assertEqual(s.unstable_cameras(), [])

    def test_slow_camera_that_never_recovers_reports_the_state(self):
        s = self.service((0, 4, 9, 2)); cam = self.slow_until_reopened(s, "cam_2")
        orig_fill = cam.fill
        def fill():
            cam.clock.reset()
            for n in range(90): cam.clock.add(n, n * 34.44, 1.796e12 + n * 34.44 + 3)
        cam.fill = fill
        with patch.object(warm, "SLOW_WAIT_S", 0.05):
            r = s.align_shutter(10.0, 3, log=lambda m: None)
        self.assertFalse(r["ok"]); self.assertIn("cam_2 프레임 간격이 정상으로 돌아오지 않음", r["reason"]); self.assertIn("34.44ms", r["reason"])
        self.assertEqual(cam.opened, 4); self.assertIsNone(r.get("spread_ms"))

    def test_gives_up_when_the_phase_does_not_move(self):
        r = self.service((0, 12, 24, 5), stuck=True).align_shutter(10.0, 4)
        self.assertFalse(r["ok"]); self.assertEqual(len(r["history"]), 5); self.assertIn("4번", r["reason"])


class GateTests(unittest.TestCase):
    """녹화 전 차단 (studio.capture)."""
    def capture(self, width, unstable=(), **cfg):
        from studio.capture import Capture
        c = Capture.__new__(Capture); c.cfg = dict(demo=False, frame_clock="counter", shutter_block_ms=12.0, shutter_align=False); c.cfg.update(cfg)
        c.preview = type("P", (), {"shutter_spread": lambda s: width, "unstable_cameras": lambda s: list(unstable)})(); return c

    def test_blocks_while_a_camera_is_running_slow(self):
        with self.assertRaisesRegex(ValueError, "cam_2"): self.capture(4.0, unstable=["cam_2"])._check_shutter()

    def test_slow_camera_starts_the_fix_in_the_background(self):
        c = self.capture(4.0, unstable=["cam_3"], shutter_align=True); jobs = []
        c.executor = type("E", (), {"submit": lambda s, fn: jobs.append(fn)})()
        with self.assertRaisesRegex(ValueError, "자동으로 다시 켜는 중"): c._check_shutter()
        self.assertEqual(jobs, [c._align_shutter])

    def test_blocks_over_the_limit_and_when_not_measured(self):
        self.assertEqual(self.capture(9.44)._check_shutter(), 9.44)
        with self.assertRaisesRegex(ValueError, "12.4ms"): self.capture(12.4)._check_shutter()
        with self.assertRaisesRegex(ValueError, "재지 못했"): self.capture(None)._check_shutter()

    def test_legacy_and_demo_are_not_checked(self):
        c = self.capture(99); c.cfg["frame_clock"] = "legacy"; self.assertIsNone(c._check_shutter())
        c = self.capture(99); c.cfg["demo"] = True; self.assertIsNone(c._check_shutter())


class DefaultTests(unittest.TestCase):
    def test_new_method_is_on_without_any_setting(self):
        from studio.core import DEFAULTS
        self.assertEqual((DEFAULTS["frame_clock"], DEFAULTS["shutter_align"], DEFAULTS["shutter_target_ms"], DEFAULTS["shutter_block_ms"]), ("counter", True, 10.0, 12.0))


class DiagTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("diag_shutter", ROOT / "tools" / "diag_shutter.py")
        self.m = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.m)

    def test_slope_crosses_the_period_edge(self):
        per = 33.3; s = [(i * 30, self.m.wrap(15 + i * 1.0, per)) for i in range(10)]
        self.assertAlmostEqual(self.m.slope_per_min(s, per), 2.0, places=6)

    def test_reports_restarts_and_drift(self):
        rnd, t = random.Random(3), [0.0]
        cams = {f"cam_{i + 1}": _FakeCam(f"cam_{i + 1}", 2.0 * i, rnd) for i in range(4)}
        def sleep(s):
            t[0] += s
            cams["cam_4"].ph += s / 60 * 1.5; cams["cam_4"].fill()
        lines = []; r = self.m.run(cams, 4, 5, lines.append, sleep=sleep, now=lambda: t[0])
        self.assertEqual(len(r["moves"]), 4); self.assertAlmostEqual(r["worst"], 1.5, delta=0.05); self.assertIn("요약", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
