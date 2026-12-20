"""Production times and service boundaries. No live dispatch, files or credentials."""
from contextlib import redirect_stdout
from datetime import date, datetime
from io import BytesIO, StringIO
from zipfile import ZipFile
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from cloud import check_daily as check
from cloud.runner import Bridge, BridgeRequestError, check_dated_rows, restore_schedule, verify_daily_receipt

DAY = date(2026, 12, 20)
ENV = {'GITHUB_REPOSITORY':'hwarim371-ops/day', 'GITHUB_EVENT_NAME':'schedule',
       'GITHUB_REF':'refs/heads/main', 'GH_TOKEN':'unused', 'GITHUB_API_URL':'https://api.github.com',
       'BRIDGE_URL':'https://script.google.com/macros/s/test/exec', 'BRIDGE_SECRET':'fake'*10,
       'GITHUB_RUN_ID':'1234', 'GITHUB_RUN_ATTEMPT':'1'}
RUN = {'status':'queued', 'display_title':'Camping job '+check.daily_ids(DAY)[0]}


def kst(stamp):
    return datetime.fromisoformat(stamp + '+09:00')


class ScheduledRecoveryTests(unittest.TestCase):
    def test_delayed_checks_are_anchored_to_the_actual_seoul_clock(self):
        for when in ('2026-12-20T22:10:00', '2026-12-20T23:34:59'):
            self.assertEqual(check.scheduled_check(kst(when), '25 * * * *'), (DAY, 'request'))
        for when in ('2026-12-20T23:35:00', '2026-12-21T00:15:00', '2026-12-21T03:29:54'):
            self.assertEqual(check.scheduled_check(kst(when), check.COMPLETION_CRON), (DAY, 'completion'))
        for when in ('2026-12-20T22:09:59', '2026-12-21T02:51:14', '2026-12-21T11:00:00'):
            self.assertIsNone(check.scheduled_check(kst(when), '25 * * * *'))

    def audit(self, answers, *, reply=None, env=ENV, phase='request', scheduled=True):
        with patch.object(check, 'datetime', wraps=datetime) as clock, \
             patch.object(check.clock, 'sleep'), patch.object(check, 'fetch_runs', side_effect=answers), \
             patch.object(Bridge, 'call', return_value=reply or {'reason':'submitted','date':str(DAY)}) as call:
            clock.now.return_value = kst('2026-12-20T22:25:00')
            result = check.audit(DAY, phase, env, scheduled=scheduled)
            return result, call

    def test_unverified_empty_or_partial_pages_are_not_absence(self):
        for obj in ({}, {'workflow_runs':[]}, {'workflow_runs':[], 'total_count':True},
                    {'workflow_runs':[], 'total_count':1}, {'workflow_runs':[None], 'total_count':1},
                    {'workflow_runs':[], 'total_count':1001}):
            response = BytesIO(json.dumps(obj).encode())
            response.headers = {}
            with patch.object(check, 'urlopen', return_value=response), self.assertRaises(ValueError):
                check.fetch_runs(ENV['GITHUB_API_URL'],ENV['GITHUB_REPOSITORY'],'unused',DAY)
        response = BytesIO(b'{"workflow_runs":[],"total_count":0}')
        response.headers = {}
        with patch.object(check, 'urlopen', return_value=response):
            self.assertEqual(check.fetch_runs(ENV['GITHUB_API_URL'], ENV['GITHUB_REPOSITORY'],'unused',DAY), [])

    def test_signed_health_probe_does_not_touch_job_ids_and_isolated_from_manual_checks(self):
        self.assertEqual(check.scheduled_check(kst('2026-12-20T21:35:00'), '25 * * * *'), (DAY, 'health'))
        result, call = self.audit([], phase='health', reply={'date':str(DAY), 'reason':'ready'})
        self.assertIsNone(result[0])
        call.assert_called_once_with('daily_health', date=str(DAY))
        for options in ({'scheduled': False},{'env':dict(ENV,GITHUB_REPOSITORY='other/repo')}):
            result, call = self.audit([],phase='health',**options)
            call.assert_not_called()
            self.assertEqual(result[0],'error')
        result, call = self.audit([], phase='health', reply={'date':str(DAY),'reason':'attention'})
        self.assertEqual(result[0],'error')

    def test_scheduled_completion_requires_a_published_snapshot_and_consistent_counts(self):
        run = dict(RUN,status='completed',conclusion='success')
        reply = dict(date=str(DAY),reason='saved',total=34,normal=34,issues=0)
        for details, expected in ((reply,None),(dict(reply,reason='issues',normal=31,issues=3),'warning'),
                                  (dict(reply,normal=33),'error'),(dict(reply,reason='unverified'),'error'),
                                  (dict(reply,normal=0,issues=34,reason='issues'),'error')):
            result, call = self.audit([[run]],phase='completion',reply=details)
            self.assertEqual(result[0],expected)
            call.assert_called_once_with('daily_receipt', date=str(DAY))
        result, call = self.audit([[run]],phase='completion',scheduled=False)
        call.assert_not_called()
        self.assertIsNone(result[0])

    def test_signed_repair_requires_an_independent_github_receipt(self):
        self.assertEqual(set(check.daily_ids(DAY)), {'599e1d08-d48a-20c9-de21-e3e91396ae7c',
                                                      'ab2f51e3-44cf-8cfc-8085-f4dcfa8bfb3a'})
        result, call = self.audit([[], [], [RUN]])
        call.assert_called_once_with('daily_rescue', date='2026-12-20')
        self.assertEqual(result[0], 'warning')
        self.assertIn('요청 확인', result[1])
        result, call = self.audit([[], [], [], []])
        self.assertEqual(result[0], 'error')
        self.assertEqual(call.call_count, 1)

    def test_existing_failed_or_unknown_request_never_authorizes_repair(self):
        for r in (RUN, dict(RUN, status='completed', conclusion='failure'), dict(RUN, display_title=None),
                  dict(RUN, display_title='Camping cloud job'),dict(RUN, status='completed', conclusion='cancelled'),
                  dict(RUN, status='completed', display_title='Camping job invalid'),
                  dict(RUN, display_title='Camping job '+check.daily_ids(date(2026,12,19))[0])):
            result, call = self.audit([[r]])
            call.assert_not_called()
        for opts in ({'phase':'completion'}, {'scheduled':False}, {'env':dict(ENV,GITHUB_REF='refs/heads/test')},
                     {'env':dict(ENV,GITHUB_REPOSITORY='test/day')}, {'env':dict(ENV,GITHUB_EVENT_NAME='workflow_dispatch')}):
            _, call = self.audit([[]], **opts)
            call.assert_not_called()

    def test_manual_mode_is_read_only_and_never_uses_bridge_secrets(self):
        with patch.dict('os.environ', {'GITHUB_EVENT_NAME':'workflow_dispatch'}, clear=True), \
             patch('sys.argv', ['check_daily','--phase','auto']), patch('sys.stderr', new=StringIO()), \
             patch.object(check, 'request_recovery') as recover, self.assertRaises(SystemExit):
            check.main()
        recover.assert_not_called()

    def test_wrong_date_disabled_busy_and_unknown_responses_fail_closed(self):
        for reply in ({'date':'2026-12-19','reason':'submitted'},
                      *({'date':str(DAY),'reason':reason} for reason in
                        ('disabled','busy','missing_record','unreadable','uncertain','expired','private-detail'))):
            result, call = self.audit([[]], reply=reply)
            self.assertEqual(result[0], 'error')
            self.assertNotIn('private-detail', result[1])
            self.assertEqual(call.call_count,1)

    def test_legacy_bridge_reports_a_version_problem_without_raw_response(self):
        with patch.object(Bridge,'call',side_effect=BridgeRequestError('private','JOB_NOT_FOUND')):
            result = check.request_recovery(DAY, ENV)
        self.assertEqual(result[0], 'error')
        self.assertIn('배포', result[1])
        self.assertNotIn('private',result[1])

    def test_no_new_write_permission_and_matching_workflow_sources(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root/'.github/workflows/check-daily.yml').read_text()
        self.assertEqual(workflow,(root/'cloud/workflows/check-daily.yml').read_text())
        self.assertNotIn(': write',workflow)
        self.assertNotIn('BRIDGE_', workflow.split('Check GitHub Actions records (read only)')[-1])
        self.assertIn('github.event_name == \'schedule\'',workflow)
        self.assertIn("cron: '25 * * * *'",workflow)

    def test_legacy_bridge_infers_date_only_for_automatic_full_collection(self):
        for job_id in check.daily_ids(DAY):
            job = {'kind':'collect','payload':{'all':True,'date':str(DAY)}}
            with redirect_stdout(StringIO()):
                restore_schedule(job,job_id)
            self.assertEqual(job.get('scheduled_date'),str(DAY))
        for kind, all_rows, job_id in [('catalog',True,check.daily_ids(DAY)[0]), ('collect',False,check.daily_ids(DAY)[0]),
                                       ('collect',True,check.daily_ids(date(2026,12,19))[0])]:
            job = {'kind':kind,'payload':{'all':all_rows,'date':str(DAY)}}
            restore_schedule(job,job_id)
            self.assertNotIn('scheduled_date',job)

    def test_saved_source_issues_differ_from_empty_or_partial_results(self):
        row = dict(state='issues', total=34, completed=34, normal=31, issues=3)
        output=StringIO()
        with redirect_stdout(output):
            verify_daily_receipt({'saved':True,'daily_complete':False}, row)
        self.assertIn('점검 필요 3개', output.getvalue())
        for bad in (dict(row,completed=33),dict(row,normal=0,issues=34),dict(row,normal=30),dict(row,total=None)):
            with self.assertRaises(BridgeRequestError) as exc:
                verify_daily_receipt({'saved':True},bad)
            self.assertEqual(exc.exception.code,'DAILY_INCOMPLETE')


class DatedRecordTests(unittest.TestCase):
    def snapshot(self, *, missing=False, duplicate=False, old_result=False, old_history=False):
        now, old = str(DAY), '2026-12-19'
        rows = [dict(key='a', result={'date':now}),dict(key='b',result={'date':old if old_result else now}),
                dict(key='held',held=True),dict(key='archived',archived=True)]
        if duplicate:
            rows[1]['key']='a'
        history = {'a':[{'date':now}], 'held':[{'date':now}]}
        if not missing:
            history['b']=[{'date':old if old_history else now}]
        data=BytesIO()
        with ZipFile(data,'w') as output:
            output.writestr('state.json',json.dumps({'entries':rows}))
            output.writestr('history.json',json.dumps(history))
        return data.getvalue()

    def test_confirmed_dates_exclude_held_and_archived_rows(self):
        row=dict(state='completed',date=str(DAY),total=2,completed=2,normal=2,issues=0)
        check_dated_rows(self.snapshot(),str(DAY),row)
        self.assertEqual(row['daily_rows'],{'date':str(DAY),'targets':2,'recorded':2})
        with redirect_stdout(StringIO()):
            verify_daily_receipt({'saved':True},row)

    def test_successful_counts_do_not_mask_missing_or_duplicated_dates(self):
        for flag in ('missing','duplicate','old_result','old_history'):
            for state in ('completed','issues'):
                row=dict(state=state,date=str(DAY),total=2,completed=2,normal=1 if state=='issues' else 2,
                         issues=int(state=='issues'))
                check_dated_rows(self.snapshot(**{flag:True}),str(DAY),row)
                self.assertEqual(row['state'],'issues')
                self.assertEqual(row['daily_rows']['recorded'],1)
                with self.assertRaises(BridgeRequestError) as error:
                    verify_daily_receipt({'saved':True},row)
                self.assertEqual(error.exception.code,'DAILY_INCOMPLETE')

    def test_a_stopped_job_is_not_reclassified_by_reconciliation(self):
        row=dict(state='stopped',date=str(DAY),total=2,completed=1,normal=1,issues=0)
        check_dated_rows(self.snapshot(missing=True),str(DAY),row)
        self.assertEqual(row['state'],'stopped')
