"""미리보기는 프레임이 생기는 즉시 화면으로 넘긴다 (주기적으로 들여다보지 않는다).
예전: JPEG 변환 · 전송이 각자 33ms(Windows 에서는 실제 약 47ms)마다 들여다봐서 67ms 마다 오는 프레임과 박자가 어긋났다
→ 화면에 50ms · 100ms 간격이 번갈아 나가 끊겨 보였다 (실측 2026-12-01: 중간 51ms · 상위 10% 101ms)."""
import threading, time, unittest
from unittest import mock
import numpy as np
from studio import warm

class PreviewPacingTests(unittest.TestCase):
    def service(self):
        # 실제 장치를 찾거나 다시 여는 스레드(_watch_loop)는 돌리지 않는다 — 테스트가 이 PC 의 진짜 카메라를 건드리면 안 된다
        with mock.patch.object(warm.rv,'discover_devices',return_value=[]), mock.patch.object(warm,'_device_info',return_value={}), \
             mock.patch.object(warm.WarmCameraService,'_watch_loop',lambda self:None):
            svc=warm.WarmCameraService()
        cams={}
        for i in range(4):
            cam=warm.WarmCamera('cam_%d'%(i+1),'S%d'%i); cam.on_preview=svc._wake_encoder; cam.last_frame_at=time.time()+3600; cams[cam.camera_id]=cam
        svc._cameras=cams
        return svc,cams
    def push(self,cam):
        """카메라 스레드가 미리보기 프레임을 새로 잡은 것처럼."""
        with cam._lock: cam._latest=np.full((48,64,3),7,np.uint8)
        cam.on_preview()
    def test_new_frame_reaches_the_stream_without_polling_delay(self):
        svc,cams=self.service(); seen=svc.jpeg_seq; delays=[]
        for n in range(20):
            cam=cams['cam_%d'%(n%4+1)]; t=time.perf_counter(); self.push(cam)
            now=svc.wait_preview(seen,1.0); delays.append(time.perf_counter()-t)
            self.assertGreater(now,seen); seen=now; self.assertIsNotNone(cam.get_frame_jpeg())
            time.sleep(0.01)
        delays.sort()
        self.assertLess(delays[len(delays)//2],0.02,delays)   # 예전 방식이면 변환 주기(33ms 이상)를 기다렸다
    def test_wait_returns_after_timeout_when_nothing_new(self):
        svc,_=self.service(); t=time.perf_counter(); seq=svc.wait_preview(svc.jpeg_seq,0.1); dt=time.perf_counter()-t
        self.assertEqual(seq,svc.jpeg_seq); self.assertGreaterEqual(dt,0.08); self.assertLess(dt,0.5)
    def test_wait_returns_at_once_when_already_newer(self):
        svc,cams=self.service(); old=svc.jpeg_seq; self.push(cams['cam_1']); svc.wait_preview(old,1.0)
        t=time.perf_counter(); self.assertGreater(svc.wait_preview(old,1.0),old); self.assertLess(time.perf_counter()-t,0.05)
    def test_frames_arriving_while_encoding_are_not_left_waiting(self):
        # 변환하는 사이에 다른 카메라 프레임이 와도 (깨움 신호가 겹쳐도) 다음 차례에 바로 변환된다
        svc,cams=self.service(); seen=svc.jpeg_seq
        for cam in cams.values(): self.push(cam)
        deadline=time.time()+1.0
        while time.time()<deadline and not all(c._jpeg for c in cams.values()): seen=svc.wait_preview(seen,0.2)
        self.assertTrue(all(c._jpeg for c in cams.values()))

class PreviewWaitApiTests(unittest.TestCase):
    def test_demo_wait_follows_15fps_ticks(self):
        from studio.capture import Capture
        cap=Capture.__new__(Capture); cap.cfg=dict(demo=True,capture_width=64,capture_height=48)
        seen,frames=cap.preview_wait(-1,0.25); self.assertEqual(set(frames),{'cam_1','cam_2','cam_3','cam_4'})
        t=time.perf_counter(); nxt,frames2=cap.preview_wait(seen,0.25); dt=time.perf_counter()-t
        self.assertGreater(nxt,seen); self.assertLess(dt,0.2)
        self.assertIsNot(frames2['cam_1'],frames['cam_1'])   # 새 틱이면 새 프레임

if __name__=='__main__': unittest.main()
