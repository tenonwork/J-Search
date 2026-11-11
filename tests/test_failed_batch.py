"""Failed-batch preservation: a storage bug must not lose a completed fetch."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

import run


class FailedBatchDumpTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_dir = run.FAILED_BATCH_DIR
        run.FAILED_BATCH_DIR = Path(self.tempdir.name) / 'failed_batches'

    def tearDown(self):
        run.FAILED_BATCH_DIR = self.old_dir
        self.tempdir.cleanup()

    def test_dump_writes_timestamped_json_with_every_job(self):
        jobs = [
            {
                'title': 'Backend Engineer',
                'company': 'Acme',
                'url': 'https://example.com/1',
                'origin': 'jobicy',
                'posted_at': '2026-11-10T00:00:00+00:00',
            },
            {
                'title': 'SRE',
                'company': 'Globex',
                'url': 'https://example.com/2',
                'origin': 'hn',
                'posted_at': '',
            },
        ]
        buffer = StringIO()
        with redirect_stdout(buffer):
            path = run._dump_failed_batch(
                'global', jobs, AttributeError('boom'),
                {'jobicy': {'fetched': 2, 'error': ''}},
            )

        self.assertTrue(path.exists())
        self.assertTrue(path.name.endswith('-global.json'))
        payload = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(payload['scope'], 'global')
        self.assertEqual(payload['error'], 'boom')
        self.assertEqual(payload['job_count'], 2)
        self.assertEqual(
            [job['url'] for job in payload['jobs']],
            ['https://example.com/1', 'https://example.com/2'],
        )
        self.assertEqual(payload['fetch_stats']['jobicy']['fetched'], 2)
        self.assertIn(str(path), buffer.getvalue())

    def test_store_failure_dumps_the_fetch_then_aborts_nonzero(self):
        jobs = [{
            'title': 'Engineer',
            'company': 'Acme',
            'url': 'https://example.com/1',
            'origin': 'hn',
            'score': 0,
            'matches': [],
            'redFlags': [],
        }]
        saved = Path('C:/tmp/failed-batch.json')
        buffer = StringIO()
        with mock.patch.object(
            run, '_store_batch', side_effect=AttributeError(
                "'str' object has no attribute 'get'"
            ),
        ), mock.patch.object(
            run, '_dump_failed_batch', return_value=saved,
        ) as dump, mock.patch.object(
            run, '_abort_failed_run',
        ) as abort, redirect_stdout(buffer):
            with self.assertRaises(AttributeError):
                run._store_or_abort(jobs, 'global', {'hn': {'fetched': 1}})

        dump.assert_called_once()
        self.assertEqual(dump.call_args.args[0], 'global')
        self.assertEqual(dump.call_args.args[1], jobs)
        abort.assert_called_once_with('global', saved)
        self.assertIn('Traceback (most recent call last)', buffer.getvalue())

    def test_abort_raises_nonzero_system_exit_on_the_main_thread(self):
        buffer = StringIO()
        with redirect_stdout(buffer), self.assertRaises(SystemExit) as caught:
            run._abort_failed_run('global', 'data/failed_batches/x.json')

        self.assertEqual(caught.exception.code, 1)
        self.assertIn('Aborting the global run', buffer.getvalue())

    def test_dump_write_failure_still_aborts(self):
        with mock.patch.object(
            run, '_store_batch', side_effect=AttributeError('store failed'),
        ), mock.patch.object(
            run, '_dump_failed_batch', side_effect=OSError('disk full'),
        ), mock.patch.object(run, '_abort_failed_run') as abort, \
                redirect_stdout(StringIO()):
            with self.assertRaises(AttributeError):
                run._store_or_abort([{'title': 'Engineer'}], 'global')

        abort.assert_called_once_with('global', None)


if __name__ == '__main__':
    unittest.main()
