"""Offline tests for the ATS closure check. Every company, posting and URL here is invented."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'webapp'), str(ROOT)]

import storage
import ats_liveness as L

WORKDAY_CLOSED = '{"errorCode":"S22","httpStatus":403}'
WORKDAY_OPEN = '{"jobPostingInfo":{"id":"abc"}}'


def answer(status=200, url='', text=''):
    r = MagicMock()
    r.status_code, r.url, r.text = status, url, text
    return r


def session_with(*answers):
    s = MagicMock()
    s.get.side_effect = list(answers)
    return s


class ClassifyTests(unittest.TestCase):
    def test_signals(self):
        cases = [
            ('lever', 404, '', '', L.CLOSED), ('lever', 200, '', '', L.OPEN), ('lever', 429, '', '', L.UNCLEAR),
            ('ashby', 404, '', '<title>Jobs</title>', L.CLOSED), ('ashby', 404, '', '<title>Oops</title>', L.UNCLEAR),
            ('greenhouse', 200, 'https://job-boards.greenhouse.io/acme?error=true', '', L.CLOSED),
            ('greenhouse', 200, 'https://job-boards.greenhouse.io/acme/jobs/1', 'page_title', L.UNCLEAR),
            ('greenhouse_api', 404, '', '', L.CLOSED),
            ('workable', 200, 'https://apply.workable.com/oops', '', L.CLOSED),
            ('bamboohr', 200, 'https://acme.bamboohr.com/careers', '', L.CLOSED),
            ('bamboohr', 200, 'https://acme.bamboohr.com/careers/7/detail', '{"jobOpening":{}}', L.OPEN),
            ('paylocity', 200, 'https://recruiting.paylocity.com/Recruiting/Jobs/JobNotFound', '', L.CLOSED),
            ('workday', 403, '', WORKDAY_CLOSED, L.CLOSED), ('workday', 403, '', 'blocked', L.UNCLEAR),
            ('workday', 200, '', WORKDAY_OPEN, L.OPEN),
        ]
        for check, status, url, text, expected in cases:
            with self.subTest(check=check, status=status, url=url):
                self.assertEqual(L.classify(check, status, url, text), expected)

    def test_plan(self):
        self.assertEqual(L.plan('https://jobs.lever.co/acme/abc'), ('lever', 'https://jobs.lever.co/acme/abc'))
        self.assertEqual(L.plan('https://acme.wd3.myworkdayjobs.com/en-US/careers/job/Rome/ML_R1/apply'),
                         ('workday', 'https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/careers/job/Rome/ML_R1'))
        self.assertEqual(L.plan('https://acme.bamboohr.com/careers/7'), ('bamboohr', 'https://acme.bamboohr.com/careers/7/detail'))
        self.assertIsNone(L.plan('https://www.linkedin.com/jobs/view/1'))
        self.assertIsNone(L.plan('https://acme.icims.com/jobs/1'))

    def test_greenhouse_falls_back_to_api(self):
        url = 'https://boards.greenhouse.io/acme/jobs/42'
        s = session_with(answer(200, url, 'page_title'), answer(404))
        self.assertEqual(L.verdict(url, s), L.CLOSED)
        self.assertEqual(s.get.call_args_list[1].args[0], 'https://boards-api.greenhouse.io/v1/boards/acme/jobs/42')

    def test_errors_are_unclear(self):
        s = session_with(TimeoutError('slow'))
        self.assertEqual(L.verdict('https://jobs.lever.co/acme/abc', s), L.UNCLEAR)


class AtsClosureAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = patch.object(storage, '_DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.backups = patch.object(storage, '_BACKUP_DIR', str(Path(self.tmp.name) / 'backups'))
        self.db.start(); self.backups.start()
        storage.init_db()
        import app
        self.app = app

    def tearDown(self):
        self.db.stop(); self.backups.stop(); self.tmp.cleanup()

    def test_closed_ats_jobs_leave_the_feed(self):
        def job(n, direct):
            return {'job_url': f'https://www.linkedin.com/jobs/view/{n}', 'job_url_direct': direct,
                    'site': 'linkedin', 'title': 'ML engineer', 'company': 'Acme', 'description': 'x' * 200}
        storage.upsert_jobs([
            job(1, 'https://jobs.lever.co/acme/a'),   # closed, no verdict -> archived
            job(2, 'https://jobs.lever.co/acme/b'),   # closed, liked -> never asked, stays
            job(3, 'https://jobs.lever.co/acme/c'),   # open -> stays
            job(4, 'https://acme.example/careers/d'), # unknown vendor -> never asked
        ])
        storage.set_feedback('https://www.linkedin.com/jobs/view/2', 'like', title='ML engineer', company='Acme', site='linkedin')
        s = session_with(answer(404), answer(200))
        self.assertEqual(self.app._check_ats_closures(session=s), 1)
        self.assertEqual(s.get.call_count, 2)
        self.assertEqual(storage.get_job('https://www.linkedin.com/jobs/view/1')['archive_reason'], 'closed_at_source')
        for n in (2, 3, 4):
            self.assertIsNone(storage.get_job(f'https://www.linkedin.com/jobs/view/{n}')['archived_at'])


if __name__ == '__main__':
    unittest.main()
