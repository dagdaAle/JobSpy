"""Auto-apply: webapp endpoints with the worker mocked, and worker helpers without aihawk. Offline."""
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'webapp'), str(ROOT), str(ROOT / 'apply')]
import storage

ATS = 'https://jobs.example-ats.com/acme/123'


def _resp(status, data=None):
    return MagicMock(status_code=status, ok=200 <= status < 300, json=MagicMock(return_value=data or {}))


class AutoApplyEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = patch.object(storage, '_DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.db.start()
        storage.init_db()
        import app
        self.app = app
        for area in app._AREAS:
            area.store.init_tables()
        app._AUTO_RUNS.clear()
        storage.upsert_jobs([dict(job_url='https://www.linkedin.com/jobs/view/1', site='linkedin', title='Dev',
                                  company='Acme', location='Verona')])
        storage.upsert_jobs([dict(job_url=ATS, site='manual', title='Dev', company='Acme', location='Verona')])
        from fastapi.testclient import TestClient
        self.client = TestClient(app.app)

    def tearDown(self):
        self.db.stop(); self.tmp.cleanup()

    def start(self, url, dry_run=True, worker=None):
        with patch.object(self.app.requests, 'post', return_value=worker or _resp(202, {'run_id': 'r1'})) as post, \
             patch.object(self.app, '_auto_poll') as poll:  # the test drives the poll itself
            r = self.client.post('/applications/auto', json={'job_url': url, 'dry_run': dry_run})
        return r, post, poll

    def notes(self, url):
        return [e['content']['text'] for e in storage.application_events(url) if e['kind'] == 'note']

    def test_linkedin_url_is_refused(self):
        r, post, _ = self.start('https://www.linkedin.com/jobs/view/1')
        self.assertEqual(r.status_code, 422)
        self.assertIn('ATS', r.json()['detail'])
        post.assert_not_called()

    def test_busy_worker_passes_409(self):
        r, _, _ = self.start(ATS, worker=_resp(409))
        self.assertEqual(r.status_code, 409)
        self.assertNotIn(ATS, storage.get_applications())

    def run_to_end(self, dry_run, final):
        r, post, _ = self.start(ATS, dry_run=dry_run)
        self.assertEqual((r.status_code, r.json()), (202, {'run_id': 'r1', 'status': 'running'}))
        self.assertEqual(post.call_args.kwargs['json']['url'], ATS)
        self.assertEqual(self.notes(ATS), [f"auto_apply started ({'dry run' if dry_run else 'real'})"])
        with patch.object(self.app, '_AUTO_POLL_S', 0), \
             patch.object(self.app.requests, 'get', side_effect=[_resp(200, {'status': 'running'}), _resp(200, final)]):
            self.app._auto_poll(ATS, 'r1', dry_run)
        return storage.get_applications()[ATS]

    def test_real_submitted_marks_applied(self):
        app_row = self.run_to_end(False, {'status': 'submitted', 'summary': 'Sent.', 'reason': ''})
        self.assertEqual(app_row['status'], 'applied')
        self.assertTrue(app_row['applied_on'])
        self.assertIn('auto_apply submitted: Sent.', self.notes(ATS))

    def test_dry_run_submitted_does_not_mark_applied(self):
        app_row = self.run_to_end(True, {'status': 'submitted', 'summary': 'Ready.', 'reason': ''})
        self.assertEqual(app_row['status'], 'to_apply')

    def test_blocked_records_reason(self):
        self.run_to_end(False, {'status': 'blocked', 'summary': 'Captcha.', 'reason': 'captcha'})
        self.assertIn('auto_apply blocked (captcha): Captcha.', self.notes(ATS))
        self.assertEqual(storage.get_applications()[ATS]['status'], 'to_apply')

    def test_get_run_adds_vnc_url(self):
        self.start(ATS)
        with patch.object(self.app.requests, 'get', return_value=_resp(200, {'run_id': 'r1', 'status': 'running'})), \
             patch.dict('os.environ', {'APPLY_VNC_URL': 'https://vnc.example'}):
            r = self.client.get('/applications/auto', params={'url': ATS})
        self.assertEqual(r.json()['vnc_url'], 'https://vnc.example')
        self.assertEqual(self.client.get('/applications/auto', params={'url': 'nope'}).status_code, 404)


class WorkerHelperTests(unittest.TestCase):
    def setUp(self):
        import worker
        self.worker = worker
        self.tmp = tempfile.TemporaryDirectory()
        self.data = patch.object(worker, 'DATA', Path(self.tmp.name))
        self.data.start()

    def tearDown(self):
        self.data.stop(); self.tmp.cleanup()

    def test_guidance_composition(self):
        g = self.worker.compose_guidance
        site, mail = SimpleNamespace(instructions='SITE'), SimpleNamespace(instructions='MAIL')
        self.assertEqual(g(site, (mail,)), 'SITE\n\nOn every site, not only this one:\n\nMAIL')
        self.assertEqual(g(None, ()), '')
        self.assertEqual(g(site, ()), 'SITE')

    def test_accounts_round_trip(self):
        self.assertEqual(self.worker.load_accounts(), {})
        self.worker.save_account('acme.wd3.myworkdayjobs.com', 'a@example.com')
        email, made_at = self.worker.load_accounts()['acme.wd3.myworkdayjobs.com']
        self.assertEqual(email, 'a@example.com')
        self.assertTrue(made_at)

    def test_answers_email(self):
        self.assertEqual(self.worker.answers_email('email: a@example.com\nphone: 1'), 'a@example.com')
        self.assertEqual(self.worker.answers_email('just free text'), '')
        self.assertEqual(self.worker.answers_email(': : bad'), '')


if __name__ == '__main__':
    unittest.main()
