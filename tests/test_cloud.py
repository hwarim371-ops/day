import base64
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_manager import fixture, FakeCollector
from booking_manager import Manager
import booking_file_lock
import naver_room_booking_upgraded as core
from cloud.snapshot import digest, pack, unpack, FILES, legacy_viewer_entry
from cloud.runner import Bridge, BridgeRequestError, backfill_catalogs, envelope, execute, run
from cloud.build import APP_FILES, web_html

JOB = '9d5db4ef-5c77-4e4c-a461-165c239545ec'


class FakeBridge:
    def __init__(self, stop=False):
        self.stop = stop
        self.calls = []

    def call(self, action, **kwargs):
        self.calls.append((action, kwargs))
        return {'stopRequested': self.stop}


class CloudTests(unittest.TestCase):
    def test_repeated_catalog_audits_keep_details_once_in_history_and_publish_current_receipt(self):
        details = [{"key": "a", "prices_saved": 1}]
        report = {"rows": details, "prices_saved": 1, "source_job_id": "source"}
        job = {"kind": "catalog", "state": "completed", "catalog_review": report, "ai_review": report}
        current = {**self.manager.job, **job}
        different = {**job, "ai_review": {**report, "rows": [{"outcome": "needs_review"}]}}
        self.manager.job = current
        self.manager.data["jobs"] = [current, dict(job), different]
        self.manager.persist()
        latest, prior, separate = json.loads(self.manager.state_path.read_bytes())["jobs"]
        self.assertEqual(latest["ai_review"], report)
        self.assertEqual(prior["catalog_review"], report)
        self.assertEqual(prior["ai_review"], {"prices_saved": 1, "source_job_id": "source"})
        self.assertEqual(separate["ai_review"], different["ai_review"])

    def test_historical_catalog_backfill_is_optional_checksummed_and_resumable(self):
        claim = {'job': {'kind': 'catalog', 'payload': {'all': True}}}
        manager = self.manager
        other = {'12345': {'checked_at': '2026-11-21T22:00:00', 'snapshot': {'roomCards': []}}}
        with patch.dict(manager.data, {'catalogs': other}):
            bundle = pack(manager)
        saved = {'sha256': digest(bundle), 'bundle': base64.b64encode(bundle).decode()}
        bridge = FakeBridge()
        with patch.object(bridge, 'call', side_effect=[saved, dict(saved, sha256='0'*64),
                          {'missing': True}, {'missing': True}]) as read, \
                patch.object(manager, 'ingest_catalog_history', create=True) as ingest:
            backfill_catalogs(bridge, manager, claim)
            self.assertFalse(read.called)
            claim['catalog_history_as_of'] = '2026-12-06'
            backfill_catalogs(bridge, manager, {**claim, 'job': {'kind': 'collect', 'payload': {'all': True}}})
            self.assertFalse(read.called)
            self.assertNotIn('weekly_catalog_backfill_v1', manager.data)
            backfill_catalogs(bridge, manager, claim)
            ingest.assert_called_once_with(other)
            self.assertEqual(manager.data['weekly_catalog_backfill_v1']['completed'], [1])
            backfill_catalogs(bridge, manager, claim)
            self.assertEqual(read.call_count, 2)
            claim['catalog_history_as_of'] = '2026-12-07'
            backfill_catalogs(bridge, manager, claim)
            self.assertEqual([c.kwargs['week'] for c in read.call_args_list], [1, 2, 2, 3])
            reopened = Manager(manager.store.folder)
            claim['catalog_history_as_of'] = '2026-12-08'
            backfill_catalogs(bridge, reopened, claim)
            self.assertEqual(read.call_count, 4)

    def test_browser_runner_is_pinned_to_supported_os(self):
        workflow = (Path(__file__).resolve().parents[1] / "cloud/workflows/collect.yml").read_text(encoding="utf-8")
        self.assertIn("runs-on: ubuntu-24.04", workflow)
        self.assertNotIn("runs-on: ubuntu-latest", workflow)
        self.assertIn("room_reconcile.py", APP_FILES)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        fixture(self.folder)
        self.manager = Manager(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def test_hmac_matches_wire_contract(self):
        value = envelope('x' * 40, {'action': 'claim', 'job_id': JOB, '한글': '객실'}, 123456, JOB)
        material = f"123456\n{JOB}\n{value['payload']}"
        self.assertEqual(value['signature'], hmac.new(b'x' * 40, material.encode(), hashlib.sha256).hexdigest())
        self.assertEqual(json.loads(base64.b64decode(value['payload']))['한글'], '객실')

    def test_bridge_rejects_other_hosts_and_job_injection(self):
        for url in ['http://script.google.com/macros/s/id/exec', 'https://attacker.test/exec', 'https://script.google.com/macros/s/id/exec?secret=x']:
            with self.assertRaises(ValueError):
                Bridge(url, 'x' * 40, JOB, '123:1')
        with self.assertRaises(ValueError):
            Bridge('https://script.google.com/macros/s/id/exec', 'x' * 40, '../job', '123:1')

    def test_round_trip_preserves_data_rules_history(self):
        self.manager.store.meta['room_rules'] = {'123456789': {'notice': {'mode': 'exclude'}}}
        before = self.manager.store.db.read_bytes()
        bundle = pack(self.manager)
        with tempfile.TemporaryDirectory() as temp:
            state = unpack(bundle, temp, digest(bundle))
            restored = Manager(temp)
            self.assertEqual(restored.store.db.read_bytes(), before)
            self.assertTrue(state['cloud'])
            self.assertEqual(restored.rules('123456789')['notice']['mode'], 'exclude')
            self.assertEqual(len(json.loads((Path(temp) / 'history.json').read_text()) ), 3)

    def test_bad_hash_does_not_write(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                unpack(pack(self.manager), temp, '0' * 64)
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_zip_traversal_and_duplicates_rejected(self):
        for names in [['../../escape'], ['db.xlsx', 'db.xlsx']]:
            output = io.BytesIO()
            with ZipFile(output, 'w') as z:
                for name in names:
                    z.writestr(name, 'bad')
            with self.assertRaises(ValueError):
                unpack(output.getvalue(), self.folder)

    def test_modified_db_does_not_match_state(self):
        original = pack(self.manager)
        with ZipFile(io.BytesIO(original)) as z:
            values = {n: z.read(n) for n in z.namelist()}
        values['db.xlsx'] += b'changed'
        output = io.BytesIO()
        with ZipFile(output, 'w') as z:
            for name, data in values.items():
                z.writestr(name, data)
        with self.assertRaisesRegex(ValueError, 'revision'):
            unpack(output.getvalue(), self.folder)

    def test_selected_collection_only_once(self):
        key = self.manager.state()['entries'][0]['key']
        payload = {'revision': self.manager.state()['revision'], 'keys': [key], 'date': '2026-09-11'}
        with patch.object(core, 'BrowserCollector', FakeCollector):
            _, progress = execute(FakeBridge(), self.manager, {'kind': 'collect', 'payload': payload})
        self.assertEqual(progress['completed'], 1)
        self.assertEqual(progress['total'], 1)
        self.assertEqual(len(self.manager.data['results']), 1)

    def test_business_refresh_never_collects_or_edits_originals(self):
        before_db = self.manager.store.db.read_bytes()
        before_result = self.manager.store.result.read_bytes()
        before_data = json.dumps(self.manager.data, sort_keys=True)
        with patch.object(core, 'BrowserCollector', side_effect=AssertionError('No browser')):
            result, progress = execute(FakeBridge(), self.manager, {'kind':'business-refresh', 'payload':{
                'revision':self.manager.state()['revision'], 'date':'2026-11-15'}})
        self.assertEqual(progress['completed'],3)
        self.assertEqual(result['assumed_closed'],0)
        self.assertEqual(before_db,self.manager.store.db.read_bytes())
        self.assertEqual(before_result,self.manager.store.result.read_bytes())
        self.assertEqual(before_data,json.dumps(self.manager.data,sort_keys=True))
        with self.assertRaises(ValueError):
            execute(FakeBridge(), self.manager, {'kind':'business-refresh','payload':{'revision':'old','date':'2026-11-15'}})
        with self.assertRaises(RuntimeError):
            execute(FakeBridge(stop=True), self.manager, {'kind':'business-refresh','payload':{'date':'2026-11-15'}})

    def test_apply_and_collect_uses_one_job_and_only_saved_keys(self):
        state = self.manager.state()
        edit = {**state['entries'][0], 'price': '65000'}
        with patch.object(core, 'BrowserCollector', FakeCollector):
            response, progress = execute(FakeBridge(), self.manager, {'kind': 'apply', 'payload': {
                'revision': state['revision'], 'edits': [edit], 'collect_after': True, 'date': '2026-09-27'}})
        self.assertEqual(response['keys'], [edit['key']])
        self.assertEqual(progress['completed'], 1)
        self.assertEqual(progress['total'], 1)
        self.assertEqual(self.manager.store.entries()[0][0].price, '65000')
        self.assertEqual(list(self.manager.data['results']), [edit['key']])

    def test_invalid_combined_date_cannot_modify_db(self):
        state = self.manager.state()
        before = self.manager.store.db.read_bytes()
        with self.assertRaises(ValueError):
            execute(FakeBridge(), self.manager, {'kind': 'apply', 'payload': {
                'revision': state['revision'], 'edits': [{**state['entries'][0], 'price': '1'}],
                'collect_after': True, 'date': 'not-a-date'}})
        self.assertEqual(before, self.manager.store.db.read_bytes())

    def test_mixed_proposal_batch_is_validated_before_any_write(self):
        state = self.manager.state()
        before = self.manager.store.db.read_bytes()
        edits = [{**state['entries'][0], 'price': '100'},
                 {**state['entries'][1], 'from_proposal': True}]
        with self.assertRaises(ValueError):
            self.manager.apply({'revision': state['revision'], 'edits': edits})
        self.assertEqual(before, self.manager.store.db.read_bytes())

    def test_replayed_zero_is_visible_without_replacing_original_observations(self):
        state = self.manager.state()
        entry = state["entries"][0]
        key, day = entry["key"], "2026-08-01"
        stored = {"date": day, "selected_day_sales": None, "occupancy_evidence": "unknown"}
        self.manager.data["history_reviews"][key] = {day: stored.copy()}
        projected = {"date": day, "registered": 2, "total": 2, "reserved": 0, "available": 2, "unknown": 0,
                     "inferred_available": 0, "added": 0, "priced_reserved": 0, "revenue": 0,
                     "price_basis": "ledger", "count_basis": "registered_closure"}
        entry["result"] = {"date": day, "checked_at": day + "T22:00:00", "registered_sales_replayed": True,
                           "selected_day_sales": projected, "status": "정상", "occupancy_evidence": "verified"}
        with patch.object(self.manager, "state", return_value=state), ZipFile(io.BytesIO(pack(self.manager))) as bundle:
            saved = json.loads(bundle.read("workspace.json"))
            history = json.loads(bundle.read("history.json"))
            published = json.loads(bundle.read("state.json"))
        self.assertEqual(saved["history_reviews"][key][day], stored)
        point = next(row for row in history[key] if row["date"] == day)
        self.assertIsNone(point["selected_day_sales"])
        self.assertEqual(published["entries"][0]["result"]["selected_day_sales"]["revenue"], 0)

    def test_parser_upgrade_excludes_unverified_current_totals_but_keeps_originals(self):
        from booking_business import workbook_bytes
        row = self.manager.state()['entries'][2]
        job = {'kind': 'collect', 'payload': {'date': '2026-12-02', 'keys': [row['key']],
                                               'revision': self.manager.store.entries()[1]}}
        with patch.object(core, 'BrowserCollector', FakeCollector):
            execute(FakeBridge(), self.manager, job)
        record = self.manager.data['results'][row['key']]
        record['parser_version'] = 'previous-parser'
        local = self.manager.state()['entries'][2]
        self.assertEqual((local['review_kind'], local['result']['parser_stale_only']), (None, True))
        db, result_book = self.manager.store.db.read_bytes(), self.manager.store.result.read_bytes()
        history = self.manager.store.histories()
        with patch('booking_business.workbook_bytes', wraps=workbook_bytes) as export:
            data = pack(self.manager)
        self.assertEqual(export.call_args.args[1]['entries'][2]['result'], local['result'])
        with ZipFile(io.BytesIO(data)) as archive:
            public = json.loads(archive.read('state.json'))['entries'][2]
            self.assertEqual(public['result'], local['result'])
            self.assertTrue(public['result']['stale'])
            self.assertFalse(public['result']['counting_eligible'])
            self.assertNotIn('legacy', public['result'])
            workspace = json.loads(archive.read('workspace.json'))
            self.assertEqual(workspace['results'][row['key']], record)
            self.assertNotIn('2026-12-02', workspace['history_reviews'].get(row['key'], {}))
            derived = json.loads(archive.read('history.json'))[row['key']]
            last = next(h for h in derived if h['date'] == '2026-12-02')
            self.assertEqual((last['reserved'], last['revenue']), (record['reserved'], record['revenue']))
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(archive.read('result.xlsx')), read_only=True)
            try:
                trend = next(r for r in list(wb['업체별 일별 추이'].values)[1:]
                             if r[0] == '2026-12-02' and r[1] == row['company_id'])
                self.assertEqual((trend[7], trend[10]), (record['reserved'], record['revenue']))
                section = wb[row['sheet_title']]
                values = list(section.values)
                self.assertEqual(values[-1][values[0].index('보정 예상매출')], record['revenue'])
            finally:
                wb.close()
            self.assertEqual(archive.read('db.xlsx'), db)
        self.assertEqual(self.manager.store.histories(), history)
        self.assertEqual(self.manager.state()['entries'][2], local)
        self.assertEqual(self.manager.store.result.read_bytes(), result_book)
        self.manager._record_observation(row['key'], {**record, 'status': '예약 원본 미확인',
            'counting_eligible': False, 'occupancy_evidence': 'unknown'})
        with ZipFile(io.BytesIO(pack(self.manager))) as archive:
            failed = json.loads(archive.read('history.json'))[row['key']][-1]
            self.assertEqual((failed['date'], failed['reserved'], failed['revenue']), ('2026-12-02', None, None))
        with patch.object(core, 'BrowserCollector', FakeCollector):
            execute(FakeBridge(), self.manager, job)
        with ZipFile(io.BytesIO(pack(self.manager))) as archive:
            fresh = json.loads(archive.read('state.json'))['entries'][2]['result']
            self.assertFalse(fresh['stale'])
            self.assertNotIn('legacy', fresh)

    def test_legacy_viewer_requires_explicit_healthy_parser_only_evidence(self):
        old = {'parser_version': 'older', 'status': '정상', 'stale': True, 'parser_stale_only': True}
        for extra in ({}, {'review_kind':'source'}, {'review_kind':'inventory'}, {'review_kind':None,'changed':True},
                      {'review_kind':None,'review_recollection_pending':True}, {'review_kind':None,'pending_collection':True},
                      {'review_kind':None,'archived':True}):
            row = {'result': old, **extra}
            self.assertIs(legacy_viewer_entry(row, 'current'), row)
        for extra in ({'status':'수집 실패'}, {'stale':False}, {'parser_stale_only':False}, {'parser_stale_only':'true'},
                      {'counting_eligible':False}, {'pricing_verified':False},
                      {'superseded':True}, {'legacy':True}, {'parser_version':'current'}, {'parser_version':None}):
            row = {'review_kind':None, 'result':{**old, **extra}}
            self.assertIs(legacy_viewer_entry(row, 'current'), row)

    def test_editor_state_omits_raw_card_text_but_preserves_snapshot(self):
        state = self.manager.state()
        company = state['entries'][0]['company_id']
        self.manager.data['catalogs'][company] = {'snapshot': {'roomCards': [
            {'title': 'A-1', 'itemKey': 'a1', 'text': 'A-1 ' + 'details ' * 1000}]}}
        item = self.manager.state()['entries'][0]['item_groups']['room'][0]
        self.assertNotIn('text', item)
        self.assertEqual(item['itemKey'], 'a1')
        self.assertIn('text', self.manager.data['catalogs'][company]['snapshot']['roomCards'][0])

    def test_stop_before_mutation_keeps_db(self):
        before = self.manager.store.db.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'stopped'):
            execute(FakeBridge(stop=True), self.manager, {'kind': 'apply', 'payload': {}})
        self.assertEqual(before, self.manager.store.db.read_bytes())

    def test_archive_uses_existing_validation(self):
        key = self.manager.state()['entries'][0]['key']
        response, outcome = execute(FakeBridge(), self.manager, {'kind': 'archive', 'payload': {
            'keys': [key], 'revision': self.manager.state()['revision'], 'archived': True}})
        self.assertEqual(response, {'count': 1})
        self.assertEqual(outcome['state'], 'completed')
        self.assertTrue(self.manager.state()['entries'][0]['archived'])

    def test_terminal_claim_never_repeats_collection(self):
        bridge = FakeBridge()
        bridge.call = lambda *args, **kwargs: {'terminal': True, 'saved': True, 'state': 'completed'}
        with patch('booking_manager.Manager') as factory:
            run(bridge)
            factory.assert_not_called()

    def test_unsaved_terminal_claim_is_not_reported_as_success(self):
        for state in ['failed', 'interrupted', 'stopped', 'completed', None]:
            bridge = FakeBridge()
            bridge.call = lambda *args, **kwargs: {'terminal': True, 'state': state, 'saved': False}
            with patch('booking_manager.Manager') as factory:
                with self.assertRaises(BridgeRequestError) as error:
                    run(bridge)
                self.assertEqual(error.exception.code, 'JOB_NOT_COMPLETED')
                factory.assert_not_called()

    def test_work_start_is_acknowledged_before_execute(self):
        bundle = pack(self.manager)
        bridge = FakeBridge()
        def call(action, **kwargs):
            bridge.calls.append((action, kwargs))
            if action == 'claim':
                return {'lease': 'test', 'bundle': base64.b64encode(bundle).decode(),
                        'sha256': digest(bundle), 'job': {'kind': 'collect', 'payload': {}}}
            if action == 'progress':
                return {'stopRequested': False}
            return {'saved': True}
        bridge.call = call
        def work(*args):
            self.assertEqual([x[0] for x in bridge.calls], ['claim', 'progress'])
            return {}, {'state': 'completed', 'completed': 1, 'total': 1}
        with patch('cloud.runner.execute', side_effect=work):
            run(bridge)
        self.assertEqual([x[0] for x in bridge.calls], ['claim', 'progress', 'progress', 'commit'])

    def test_saved_partial_daily_run_is_flagged_without_a_failure_write_or_rerun(self):
        bundle = pack(self.manager)
        bridge = FakeBridge()
        responses = [
            {'lease':'test', 'bundle':base64.b64encode(bundle).decode(), 'sha256':digest(bundle),
             'job':{'kind':'collect', 'payload':{}, 'scheduled_date':'2026-12-12'}},
            {'stopRequested':False}, {'stopRequested':False}, {'saved':True, 'daily_complete':False},
        ]
        with patch.object(bridge, 'call', side_effect=responses) as call, \
                patch('cloud.runner.execute', return_value=({}, {'state':'issues', 'completed':2, 'total':2, 'issues':1})):
            with self.assertRaises(BridgeRequestError) as error:
                run(bridge)
            self.assertEqual(error.exception.code, 'DAILY_INCOMPLETE')
            self.assertEqual([item.args[0] for item in call.call_args_list], ['claim', 'progress', 'progress', 'commit'])

        with patch.object(bridge, 'call', return_value={
                'terminal':True, 'saved':True, 'state':'issues', 'daily_complete':False}) as call:
            with self.assertRaises(BridgeRequestError) as error:
                run(bridge)
            self.assertEqual(error.exception.code, 'DAILY_INCOMPLETE')
            call.assert_called_once_with('claim', startup_recovery=True)

    def test_scheduled_observations_after_midnight_do_not_replace_the_earlier_result(self):
        class Clock(datetime):
            current = datetime(2026, 12, 12, 14, 59, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return cls.current.replace(tzinfo=None)
                return cls.current.astimezone(tz)

        class MidnightCollector(FakeCollector):
            reads = 0
            fail_after_midnight = False

            def get_snapshot(self, company):
                MidnightCollector.reads += 1
                if MidnightCollector.reads == 2:
                    Clock.current = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
                    if MidnightCollector.fail_after_midnight:
                        raise RuntimeError('simulated collector timeout')
                return super().get_snapshot(company)

        day = '2026-12-12'
        for fail_after_midnight in (False, True):
            with self.subTest(fail_after_midnight=fail_after_midnight), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                fixture(folder)
                manager = Manager(folder)
                payload = {'all':True, 'date':day, 'revision':manager.state()['revision']}
                job = {'kind':'collect', 'payload':payload, 'scheduled_date':day}
                Clock.current = datetime(2026, 12, 12, 14, 59, tzinfo=timezone.utc)
                MidnightCollector.reads = 0
                MidnightCollector.fail_after_midnight = fail_after_midnight
                with patch('booking_manager.datetime', Clock), patch.object(core, 'BrowserCollector', MidnightCollector):
                    _, result = execute(FakeBridge(), manager, job)
                    self.assertEqual(result['state'], 'stopped')
                    self.assertEqual(result['completed'], 1)
                    self.assertTrue(result['date_closed'])
                    self.assertEqual(MidnightCollector.reads, 2)
                    self.assertEqual(sum(row.get('date') == day for row in manager.data['results'].values()), 1)
                    with self.assertRaisesRegex(ValueError, '날짜가 지나'):
                        execute(FakeBridge(), manager, job)

    def test_daily_commit_protects_the_master_even_for_partial_results_and_legacy_claims(self):
        from openpyxl import load_workbook
        bundle = pack(self.manager)
        def edit_workbook(m):
            workbook = load_workbook(m.store.db)
            workbook.active["Z1"] = "modified during booking collection"
            workbook.save(m.store.db)
            workbook.close()

        for edit, protected in (
            (edit_workbook, True),
            (lambda m: m.store.meta.update(unit_prices={"example": {"A-1": 89000}}), True),
            (lambda m: m.data["room_bindings"].update(example={"A-1": "changed"}), True),
            (lambda m: m.data["catalog_unit_bindings"].update(example={"A-1": {"item_key": "changed"}}), True),
            (lambda m: m.data["catalogs"].update(example={"snapshot": {"roomCards": []}}), True),
            (lambda m: m.data["catalog_evidence"].update(example={"A-1": {}}), True),
            (lambda m: m.store.meta.update(changed=[], review_recollection_pending={}, catalog_prices={}), False),
        ):
            with self.subTest(edit=edit):
                bridge = FakeBridge()
                def call(action, **kwargs):
                    bridge.calls.append((action, kwargs))
                    if action == 'claim':
                        return {'lease': 'cloud', 'bundle': base64.b64encode(bundle).decode(), 'sha256': digest(bundle),
                                'catalog_history_as_of': '2026-12-06', 'job': {'kind': 'collect', 'payload': {'all': True}}}
                    return {'stopRequested': False, 'saved': True}
                bridge.call = call
                def work(_, manager, job, state):
                    edit(manager)
                    return {}, {'state': 'issues', 'completed': 1, 'total': 3}
                with patch('cloud.runner.execute', side_effect=work):
                    if protected:
                        with self.assertRaisesRegex(RuntimeError, "원장 변경"):
                            run(bridge)
                    else:
                        run(bridge)
                actions = [action for action, _ in bridge.calls]
                self.assertNotIn('catalog_history', actions)
                self.assertEqual(actions[-1], 'fail' if protected else 'commit')
                self.assertEqual('commit' in actions, not protected)

    def test_lock_contention(self):
        path = self.folder / 'lock'
        path.write_bytes(b'0')
        with path.open('r+b') as first, path.open('r+b') as second:
            booking_file_lock.acquire(first)
            try:
                with self.assertRaises(OSError):
                    booking_file_lock.acquire(second)
            finally:
                booking_file_lock.release(first)
            booking_file_lock.acquire(second)
            booking_file_lock.release(second)

    def test_bundle_html_has_no_secret_or_local_resource_dependency(self):
        html = web_html()
        self.assertNotIn('BRIDGE_SECRET', html)
        self.assertNotIn('GH_TOKEN', html)
        self.assertNotIn('src="/app.js"', html)
        self.assertNotRegex(html, r'<(?:link|script)\b[^>]*(?:href|src)="/desk[^"]*"')
        self.assertIn('google.script.run', html)
        self.assertLess(html.index('window.BookingDeskDrafts ='), html.index('CampingDesk.bind();'))
        self.assertLess(html.index('var BookingDeskEditor ='), html.index('CampingDesk.bind();'))
        self.assertLess(html.index('window.bookingCloudApi ='), html.index('async function api('))

    def test_naver_urls_survive_htmlservice_sanitization(self):
        html = web_html()
        self.assertNotIn('href="https://m.place.naver.com/accommodation/${', html)
        self.assertIn('href="${esc(roomUrl)}"', html)
        self.assertIn(r'const roomUrl = "https:\x2f\x2fm.place.naver.com/accommodation/"', html)
        self.assertIn(r'"https:\x2f\x2fmap.naver.com/p/search/"', html)
        app_js = (Path(__file__).resolve().parents[1] / 'app/web/app.js').read_text(encoding='utf-8')
        self.assertNotIn('https://', app_js)


if __name__ == '__main__':
    unittest.main()
