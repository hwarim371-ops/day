import io
import json
from datetime import date, datetime, timezone
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cloud.check_daily import assess, check_date, fetch_runs, run_titles


DAY = date(2026, 12, 12)
PRIMARY = 'Camping job 244a5d09-0661-ce43-7485-f1e7d73c615b'
RETRY = 'Camping job bf0fa52d-02ae-b202-5cd8-869927500400'


def run(title, status, conclusion=None):
    return {'display_title': title, 'status': status, 'conclusion': conclusion}


def response(runs, link=''):
    body = io.BytesIO(json.dumps({'workflow_runs': runs, 'total_count': 2}).encode())
    body.headers = {'Link': link}
    return body


class DailyCheckTests(unittest.TestCase):
    def test_scheduled_ids_match_the_apps_script_hashes(self):
        self.assertEqual(run_titles(DAY), {PRIMARY, RETRY})

    def test_delayed_checks_after_korean_midnight_use_yesterday(self):
        after_midnight = datetime(2026, 12, 12, 15, 8, tzinfo=timezone.utc)
        self.assertEqual(check_date(after_midnight, 'request'), DAY)
        self.assertEqual(check_date(after_midnight, 'completion'), DAY)

    def test_each_check_switches_to_today_at_its_scheduled_time(self):
        at_request = datetime(2026, 12, 12, 13, 25, tzinfo=timezone.utc)
        at_completion = datetime(2026, 12, 12, 14, 17, tzinfo=timezone.utc)
        self.assertEqual(check_date(at_request, 'request'), DAY)
        self.assertEqual(check_date(at_request, 'completion'), date(2026, 12, 11))
        self.assertEqual(check_date(at_completion, 'completion'), DAY)

    def test_unrelated_workflow_runs_do_not_satisfy_the_check(self):
        unrelated = run('Camping job 5777c102-0556-4378-a8ae-c7919d1ed35a', 'completed', 'success')
        severity, message = assess([unrelated], DAY, 'completion')
        self.assertEqual(severity, 'error')
        self.assertIn('요청 누락', message)

    def test_request_check_warns_while_the_watchdog_can_still_submit(self):
        severity, message = assess([], DAY, 'request')
        self.assertEqual(severity, 'warning')
        self.assertIn('예비 타이머', message)

    def test_unknown_run_identity_does_not_prove_a_missing_request(self):
        for title in (None, 'Camping cloud job'):
            severity, message = assess([run(title, 'queued')], DAY, 'request')
            self.assertEqual(severity, 'error')
            self.assertIn('확인할 수 없습니다', message)

    def test_request_check_accepts_queued_collection(self):
        severity, message = assess([run(PRIMARY, 'queued')], DAY, 'request')
        self.assertIsNone(severity)
        self.assertIn('요청 확인', message)

    def test_request_check_warns_when_collection_ended_unsuccessfully(self):
        severity, message = assess([run(PRIMARY, 'completed', 'failure')], DAY, 'request')
        self.assertEqual(severity, 'warning')
        self.assertIn('성공 없이 종료', message)

    def test_successful_primary_passes_completion(self):
        severity, message = assess([run(PRIMARY, 'completed', 'success')], DAY, 'completion')
        self.assertIsNone(severity)
        self.assertIn('실행 성공', message)

    def test_successful_retry_passes_completion_after_primary_failed(self):
        runs = [run(PRIMARY, 'completed', 'failure'), run(RETRY, 'completed', 'success')]
        self.assertIsNone(assess(runs, DAY, 'completion')[0])

    def test_active_retry_is_delayed_even_when_primary_failed(self):
        runs = [run(PRIMARY, 'completed', 'failure'), run(RETRY, 'in_progress')]
        severity, message = assess(runs, DAY, 'completion')
        self.assertEqual(severity, 'error')
        self.assertIn('완료 지연', message)

    def test_failed_or_cancelled_collection_fails_completion(self):
        for conclusion in ('failure', 'cancelled', 'timed_out'):
            with self.subTest(conclusion=conclusion):
                severity, message = assess([run(PRIMARY, 'completed', conclusion)], DAY, 'completion')
                self.assertEqual(severity, 'error')
                self.assertIn('실패, 중지 또는 일부 확인 필요', message)

    @patch('cloud.check_daily.urlopen')
    def test_workflow_run_lookup_reads_all_pages_from_the_same_api(self, open_url):
        other = run('another job', 'completed', 'success')
        expected = run(PRIMARY, 'completed', 'success')
        open_url.side_effect = [response([other], '<https://unused.invalid/>; rel="next"'), response([expected])]

        self.assertEqual(fetch_runs('https://api.github.com', 'owner/repo', 'test-token', DAY), [other, expected])
        self.assertEqual(open_url.call_count, 2)
        for page, call in enumerate(open_url.call_args_list, start=1):
            request = call.args[0]
            url = urlsplit(request.full_url)
            self.assertEqual(url.netloc, 'api.github.com')
            self.assertEqual(url.path, '/repos/owner/repo/actions/workflows/collect.yml/runs')
            self.assertEqual(request.get_method(), 'GET')
            self.assertEqual(parse_qs(url.query), {
                'created': ['2026-12-12T13:00:00Z..2026-12-12T14:59:59Z'],
                'event': ['workflow_dispatch'],
                'page': [str(page)],
                'per_page': ['100'],
            })


if __name__ == '__main__':
    unittest.main()
