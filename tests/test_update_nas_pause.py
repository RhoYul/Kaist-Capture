"""업데이트할 때 NAS 저장을 잠깐 멈췄다가 재시작 후 이어서 저장하는지."""
import json, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock
from fastapi.testclient import TestClient
import studio.exporter as E
from studio import update
from studio.app import create_app
from studio.core import Store, DEFAULTS, save_json
from studio.exporter import Exporter, make_bundle
from test_fastpath import episode_dir
from test_pipeline import raw_episode

SRC = Path(__file__).resolve().parents[1]


def episode(root, name):
    """episode_dir 와 같되 에피소드 ID 를 폴더 이름으로 (여러 개를 동시에 저장하려고)"""
    src = episode_dir(root, name); f = src / 'episode.json'
    meta = json.loads(f.read_text(encoding='utf-8')); meta['id'] = name; save_json(f, meta)
    return src


def wait_for(cond, timeout=15, msg=''):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = cond()
        if v: return v
        time.sleep(0.05)
    raise AssertionError('timeout: ' + msg)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        nas = self.root / 'nas'; nas.mkdir(); (self.root / 'install').mkdir()
        self.cfg = dict(DEFAULTS, role='export', data_dir=str(self.root / 'data'), nas_root=str(nas), demo=True,
                        install_root=str(self.root / 'install'),
                        transfer_token='test-transfer-0123456789', admin_password='test-admin-0123456789', worker_password='test-worker-0123456789')
    def tearDown(self): self.tmp.cleanup()
    def meta(self, ep, src): return dict(task_id='task_test', episode_id=ep, station='station-01', path=str(src))


class ExporterPauseTests(Base):
    def test_pause_finishes_current_and_holds_rest_until_resume(self):
        db = Store(self.cfg['data_dir']); ex = Exporter(self.cfg, db)
        a = episode(self.root, 'ep_20261201_100001'); b = episode(self.root, 'ep_20261201_100002')
        gate = threading.Event(); entered = threading.Event(); real = E.copy_hashed
        def slow(s, d): entered.set(); gate.wait(10); return real(s, d)
        try:
            with mock.patch.object(E, 'copy_hashed', slow):
                ex.local_begin('job_a', self.meta('ep_20261201_100001', a)); ex.local_begin('job_b', self.meta('ep_20261201_100002', b))
                self.assertTrue(entered.wait(10))
                ex.pause_nas()
                self.assertFalse(ex.wait_nas_idle(0.2))                   # 저장 중인 것은 끝까지 한다
                gate.set()
                self.assertTrue(ex.wait_nas_idle(15))
            self.assertEqual(db.get('job', 'job_a')['status'], 'done')
            time.sleep(0.5)
            self.assertEqual(db.get('job', 'job_b')['status'], 'queued')    # 다음 것은 시작하지 않는다
            ex.resume_nas()
            wait_for(lambda: db.get('job', 'job_b')['status'] == 'done', msg='job_b')
        finally:
            ex.stop_nas(); ex.pool.shutdown(wait=True)

    def test_stop_while_paused_leaves_queued_and_restart_resumes_local_and_zip(self):
        db = Store(self.cfg['data_dir']); ex = Exporter(self.cfg, db)
        ex.pause_nas()
        a = episode(self.root, 'ep_20261201_100003')
        ex.local_begin('job_l', self.meta('ep_20261201_100003', a))
        # 다른 촬영 PC 에서 ZIP 으로 다 받은 작업 (다시 켜도 묶음이 남아 있으니 이어서 저장해야 한다)
        raw = raw_episode(self.root); bundle = self.root / 'bundle.zip'; info = make_bundle(raw, bundle)
        zmeta = dict(info, task_id='task_test', episode_id='ep_test', station='station-01')
        ex.begin('job_z', zmeta); ex.chunk('job_z', 0, bundle.read_bytes()); ex.complete('job_z')
        time.sleep(0.3)
        ex.stop_nas(); ex.pool.shutdown(wait=True)                         # 서버 종료 (업데이트)
        self.assertEqual(db.get('job', 'job_l')['status'], 'queued')
        self.assertEqual(db.get('job', 'job_z')['status'], 'queued')
        ex2 = Exporter(self.cfg, Store(self.cfg['data_dir']))              # 새 코드로 다시 켬
        try:
            wait_for(lambda: db.get('job', 'job_l')['status'] in ('done', 'failed'), msg='job_l')
            self.assertEqual(db.get('job', 'job_l')['status'], 'done', db.get('job', 'job_l'))
            wait_for(lambda: db.get('job', 'job_z')['status'] in ('done', 'failed'), msg='job_z')
            self.assertEqual(db.get('job', 'job_z')['status'], 'done', db.get('job', 'job_z'))
        finally:
            ex2.stop_nas(); ex2.pool.shutdown(wait=True)


class UpdateEndpointTests(Base):
    def test_update_pauses_nas_waits_current_then_resumes_if_not_restarted(self):
        a = episode(self.root, 'ep_20261201_100001'); b = episode(self.root, 'ep_20261201_100002')
        gate = threading.Event(); entered = threading.Event(); real = E.copy_hashed
        def slow(s, d): entered.set(); gate.wait(10); return real(s, d)
        H = {'Authorization': 'Bearer ' + self.cfg['transfer_token']}
        inst = self.root / 'install'
        with mock.patch.object(E, 'copy_hashed', slow), mock.patch.object(update, 'launch_apply') as launch, mock.patch('os._exit') as exit_:
            with TestClient(create_app(self.cfg), client=('127.0.0.1', 50000)) as c:
                for key, ep, src in (('job_a', 'ep_20261201_100001', a), ('job_b', 'ep_20261201_100002', b)):
                    self.assertEqual(c.post(f'/api/transfer/{key}/local', json=self.meta(ep, src), headers=H).status_code, 200)
                self.assertTrue(entered.wait(10))
                # NAS 대기열이 있어도 업데이트를 받는다 (예전에는 409)
                _, data = update.make_bundle(SRC)
                r = c.post('/api/machine/update', content=data, headers=dict(H, **{'Content-Type': 'application/zip'}))
                self.assertEqual(r.status_code, 200, r.text); body = r.json()
                self.assertTrue(body['nas_waiting']); self.assertEqual(body['queued'], 1)
                ov = lambda: c.get('/api/machine/overview', headers=H).json()
                self.assertTrue(ov()['nas_paused'])
                wait_for(lambda: ov()['update']['status'] == 'waiting_nas', msg='waiting_nas')
                self.assertEqual(c.post('/api/machine/update', content=data, headers=H).status_code, 409)   # 중복 업데이트 막음
                self.assertEqual(c.post('/api/machine/shutdown', headers=H).status_code, 409)               # 저장 중에는 끄지 않는다
                launch.assert_not_called()
                gate.set()                                                   # 저장 중이던 에피소드가 끝나면 → 업데이트 시작
                wait_for(lambda: launch.called, msg='launch_apply')
                self.assertEqual(launch.call_args.args[1], body['version'])
                jobs = {j['id']: j['status'] for j in ov()['jobs']}
                self.assertEqual(jobs['job_a'], 'done'); self.assertEqual(jobs['job_b'], 'queued')
                # 업데이트 스크립트가 서버를 끌 수 있다 (대기열이 남아 있어도 일시정지 중이고 저장 중인 것이 없으므로)
                self.assertEqual(c.post('/api/machine/shutdown', headers=H).status_code, 200)
                wait_for(lambda: exit_.called, msg='exit')
                # 업데이트가 미뤄져(촬영 중 등) 이 서버가 계속 돌면 → 일시정지를 풀고 남은 것을 저장한다
                update._write_status(inst, status='refused', version=body['version'], message='test')
                wait_for(lambda: not ov()['nas_paused'], msg='resume')
                wait_for(lambda: {j['id']: j['status'] for j in ov()['jobs']}['job_b'] == 'done', msg='job_b done')

    def test_update_when_idle_launches_right_away(self):
        H = {'Authorization': 'Bearer ' + self.cfg['transfer_token']}
        with mock.patch.object(update, 'launch_apply') as launch:
            with TestClient(create_app(self.cfg)) as c:
                _, data = update.make_bundle(SRC)
                r = c.post('/api/machine/update', content=data, headers=H)
                self.assertEqual(r.status_code, 200, r.text); self.assertFalse(r.json()['nas_waiting'])
                wait_for(lambda: launch.called, timeout=5, msg='launch_apply')
                update._write_status(self.root / 'install', status='refused', message='test')   # 대기 스레드를 끝낸다
                wait_for(lambda: not c.get('/api/machine/overview', headers=H).json()['nas_paused'], timeout=5, msg='resume')


if __name__ == '__main__':
    unittest.main()
