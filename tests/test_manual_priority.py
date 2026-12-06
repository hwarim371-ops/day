import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_manager import fixture, DatedFakeCollector, FakeCollector
from test_cloud import FakeBridge
from booking_manager import Manager
from booking_store import entry_key
import naver_room_booking_upgraded as core
from cloud.runner import execute
from cloud.snapshot import pack, unpack


class ManualPriorityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        fixture(self.folder)
        self.manager = Manager(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def save(self, index=0, *, review_edit=False, **values):
        state = self.manager.state()
        edit = {**state['entries'][index], 'room_authority': 'manual', **values}
        return self.manager.apply({'revision': state['revision'], 'edits': [edit], 'force_manual': True,
                                   'review_edit': review_edit})

    def test_same_list_can_be_confirmed_despite_old_proposal_and_result(self):
        state = self.manager.state()
        key = state['entries'][0]['key']
        self.manager.data['proposals'][key] = {'error': 'old scan', 'review': ['notice']}
        self.manager.data['results'][key] = {'status': 'old error', 'checked_at': '2020', 'fingerprint': ''}
        self.save(from_proposal=True)
        row = self.manager.state()['entries'][0]
        self.assertEqual(row['room_authority'], 'manual')
        self.assertIsNone(row['proposal'])
        self.assertIn('재수집 대기', row['result']['status'])
        self.assertEqual(row['result']['previous_status'], 'old error')

    def test_manual_room_overrides_old_exclusion_and_automatic_review(self):
        self.save(rooms=['A-1'])
        entry = self.manager.store.entries()[0][0]
        self.manager.store.meta['room_rules'] = {entry.company_id: {'a1': {'mode': 'exclude'}}}
        snapshot = {'roomCards': [
            {'itemKey': 'a1', 'title': 'A-1', 'schemaVersion': 3, 'unitEvidence': False, 'statusLabels': ['예약마감']},
            {'itemKey': 'new', 'title': 'NEW', 'schemaVersion': 3, 'unitEvidence': True},
            {'itemKey': 'notice', 'title': '공지사항'}]}
        actual = self.manager.entry_snapshot(entry, snapshot)
        result = core.analyze_entry_snapshot(entry, actual, core.normalize_words(core.DEFAULT_STATUS_WORDS), 'matched', '')
        self.assertEqual((result.status, result.matched_count, result.reserved_count), ('정상', 1, 1))
        proposal = self.manager._proposal(entry, snapshot, self.manager.store.entries()[1])
        self.assertFalse(proposal['changed'])
        self.assertEqual(proposal['proposed'], ['A-1'])
        self.assertEqual(proposal['review'], [])

    def test_proposal_uses_the_same_matching_as_collection(self):
        entry = self.manager.store.entries()[0][2]
        snapshot = {'roomCards': [{'title': '캠핑 B-1'}, {'title': '캠핑 B-2'}]}
        result = core.analyze_entry_snapshot(entry, snapshot, [], 'matched', '')
        self.assertEqual(result.status, '정상')
        proposal = self.manager._proposal(entry, snapshot, self.manager.store.entries()[1])
        self.assertEqual((proposal['added'], proposal['removed'], proposal['changed']), ([], [], False))

    def capture_fixture(self):
        state = self.manager.state()
        owner, peer = state['entries'][:2]
        cards = [{'itemKey': f'product:/booking/3/bizes/777/items/{i}', 'title': title, 'schemaVersion': 3,
                  'unitEvidence': True, 'overnightEvidence': True, 'availabilityEvidence': True,
                  'availabilityState': 'available', 'statusLabels': []}
                 for i, title in enumerate(['A동(가야산뷰)', 'B동(논/산/하천 뷰)', 'G-1'], 1)]
        catalog = {'roomCards': cards, 'listingStable': True, 'occupancy_evidence': 'verified', 'strictRoomCards': True}
        self.manager.data['catalogs'][owner['company_id']] = {'snapshot': catalog, 'checked_at': '2026-12-03T05:49:00'}
        choices = [{'itemKey': card['itemKey'], 'mode': 'include', 'target_key': row['key']}
                   for card, row in zip(cards, [owner, owner, peer])]
        payload = {'key': owner['key'], 'revision': state['revision'], 'rules_revision': owner['rules_revision'],
                   'items_checked_at': '2026-12-03T05:49:00', 'decisions': choices, 'archive_empty_keys': []}
        return owner, peer, catalog, payload

    def test_capture_name_survives_reload_source_rename_and_batch_collection(self):
        owner, peer, catalog, payload = self.capture_fixture()
        payload['decisions'][0]['room_name'] = ' 가야산 별채 '
        saved = self.manager.approve_review(payload)
        self.assertEqual(saved['approved_rooms'][owner['key']], ['가야산 별채', 'B동(논/산/하천 뷰)'])
        self.assertEqual(set(saved['review_recollection_pending']), {owner['key'], peer['key']})
        self.manager = Manager(self.folder)
        rows = self.manager.state()['entries']
        self.assertEqual([r['room_authority'] for r in rows[:2]], ['manual', 'auto'])
        captured = next(card for card in rows[1]['item_groups']['room'] if card['itemKey']==catalog['roomCards'][0]['itemKey'])
        self.assertEqual((captured['title'], captured['room_name'], captured['target_key']),
                         ('A동(가야산뷰)', '가야산 별채', owner['key']))
        # An older page that omits the optional field must preserve the owner's name.
        payload['decisions'][0].pop('room_name')
        payload.update(revision=saved['revision'], rules_revision=rows[0]['rules_revision'])
        again = self.manager.approve_review(payload)
        self.assertEqual(again['approved_rooms'][owner['key']], saved['approved_rooms'][owner['key']])
        catalog['roomCards'][0]['title'] = '새 상품 제목'
        catalog['roomCards'][0].update(availabilityState='closed', reserved=True, statusLabels=['예약완료'], availabilityEvidence=False)
        with patch.object(core, 'BrowserCollector', FakeCollector), patch.object(FakeCollector, 'get_snapshot',
                return_value=('https://m.place.naver.com', catalog)):
            execute(FakeBridge(), self.manager, {'kind':'collect','payload':{
                'keys': [owner['key']], 'review_batch': True, 'revision': again['revision'], 'date': '2026-12-03'}})
        row = self.manager.state()['entries'][0]
        self.assertFalse(row['review_recollection_pending'])
        self.assertEqual(row['rooms'], ['가야산 별채', 'B동(논/산/하천 뷰)'])
        self.assertEqual((row['result']['reserved_rooms'], row['result']['matched']), (['가야산 별채'], 2))

    def test_named_capture_requires_unique_confirmed_identity_for_later_observation(self):
        owner, _, catalog, payload = self.capture_fixture()
        identity = catalog['roomCards'][0]['itemKey']
        catalog['roomCards'][1].update(itemKey='name:b동', overnightEvidence=False)
        payload['decisions'][1].update(itemKey='name:b동', room_name='직접 등록한 방')
        payload['decisions'][0]['room_name'] = '객실 A'
        self.manager.approve_review(payload)
        entry = self.manager.store.entries()[0][0]
        # Another product with the same display name and a weak card cannot substitute for an approved ID.
        wrong = {**catalog['roomCards'][0], 'itemKey': identity + '99', 'title': '객실 A'}
        weak = {**catalog['roomCards'][1], 'title': '직접 등록한 방'}
        sample = {**catalog, 'roomCards': [wrong, weak]}
        view, coverage = self.manager._manual_source_recheck(entry, sample, object())
        result = core.analyze_entry_snapshot(entry, self.manager.entry_snapshot(entry, view), [], 'matched', '')
        self.assertEqual((coverage['dated_missing'], result.matched_count, result.missing_count), (2, 0, 2))
        self.assertEqual(result.missing_rooms, ['객실 A', '직접 등록한 방'])
        _, _, changes = self.manager._reconcile_entry(entry, sample, catalog, object(), {}, 'scan')
        self.assertEqual(changes['missing'], ['객실 A', '직접 등록한 방'])
        self.assertEqual(changes['renamed'], [])
        self.assertNotIn('직접등록한방', changes['bindings'])
        self.assertEqual(changes['bindings']['객실a'], identity)
        repeated = {**catalog, 'roomCards': [catalog['roomCards'][0], dict(catalog['roomCards'][0])]}
        _, _, changes = self.manager._reconcile_entry(entry, repeated, catalog, object(), {}, 'scan')
        self.assertIn('객실 A', changes['missing'])

    def test_invalid_capture_name_never_changes_workbook_or_review_queue(self):
        _, _, _, payload = self.capture_fixture()
        db = self.manager.store.db.read_bytes()
        for name in ('', '   ', '\u200b', None, [], 'x'*181, '두\n줄', 'b동(논/산/하천 뷰)', 'g-1'):
            with self.subTest(name=name):
                payload['decisions'][0]['room_name'] = name
                with self.assertRaises(ValueError):
                    self.manager.approve_review(payload)
                self.assertEqual(self.manager.store.db.read_bytes(), db)
                self.assertFalse(self.manager.store.meta.get('review_recollection_pending'))

    def test_forced_stale_rooms_only_preserves_latest_metadata_and_other_rows(self):
        state = self.manager.state()
        old = state['entries'][0]
        self.save(price='70000', major='updated')
        self.manager.apply({'revision': state['revision'], 'force_manual': True, 'edits': [
            {**old, 'room_authority': 'manual', 'rooms_only': True, 'rooms': ['A-1']}]})
        entries = self.manager.store.entries()[0]
        self.assertEqual((entries[0].price, entries[0].major, entries[0].rooms), ('70000', 'updated', ['A-1']))
        self.assertEqual(entries[1].rooms, ['G-1', 'G-2'])

    def test_force_does_not_allow_automatic_stale_edits_or_unknown_keys(self):
        state = self.manager.state()
        self.save(price='70000')
        before = self.manager.store.db.read_bytes()
        with self.assertRaises(ValueError):
            self.manager.apply({'revision': state['revision'], 'force_manual': True, 'edits': [state['entries'][0]]})
        with self.assertRaises(ValueError):
            self.save(key='gone')
        self.assertEqual(self.manager.store.db.read_bytes(), before)

    def test_manual_priority_persists_through_cloud_snapshot_and_can_be_released(self):
        self.save(rooms=['A-1'])
        with tempfile.TemporaryDirectory() as folder:
            unpack(pack(self.manager), folder)
            restored = Manager(folder)
            self.assertTrue(restored.manual_rooms(restored.store.entries()[0][0]))
        self.save(room_authority='auto')
        self.assertFalse(self.manager.manual_rooms(self.manager.store.entries()[0][0]))

    def test_missing_manual_room_is_unknown_not_zero_booking_success(self):
        self.save(rooms=['A-1', 'NOT-ON-PAGE'])
        state = self.manager.state()
        key = state['entries'][0]['key']
        with patch.object(core, 'BrowserCollector', FakeCollector):
            _, progress = execute(FakeBridge(), self.manager, {'kind': 'collect', 'payload': {
                'keys': [key], 'revision': state['revision'], 'date': '2026-09-27'}})
        row = self.manager.state()['entries'][0]
        self.assertEqual(progress['state'], 'issues')
        self.assertIn('화면에서 확인 못한 객실 1개', row['result']['status'])
        self.assertEqual(row['rooms'], ['A-1', 'NOT-ON-PAGE'])
        self.assertEqual(row['result']['missing_rooms'], ['NOT-ON-PAGE'])
        self.assertFalse(row['changed'])
        self.assertFalse(row['pending_collection'])
        self.assertFalse(row['result']['stale'])
        self.assertTrue(row['proposal']['collection_review'])
        self.assertEqual(row['proposal']['manual_missing'], ['NOT-ON-PAGE'])
        self.assertEqual(row['proposal']['removed'], [])
        self.assertEqual(row['proposal']['proposed'], row['rooms'])
        self.assertFalse(row['proposal']['changed'])
        self.assertNotIn(key, self.manager.store.meta['changed'])
        history = self.manager.store.history(key)
        self.assertEqual(history[0]['date'], '2026-08-01')
        self.assertEqual(history[-1]['date'], '2026-09-27')
        self.assertEqual(history[-1]['occupancy_evidence'], 'unknown')
        self.assertIsNone(history[-1]['reserved'])

    def test_manual_reference_catalog_only_resolves_same_product_present_on_dated_page(self):
        self.save(rooms=['파쇄석5 (4M*9M)', 'A-2'])
        entry = self.manager.store.entries()[0][0]
        url = 'https://m.place.naver.com/accommodation/12345/room'

        def card(title, product, business=31415, **details):
            return {'title': title, 'itemKey': f'product:/booking/3/bizes/{business}/items/{product}',
                    'schemaVersion': 3, 'unitEvidence': True, 'overnightEvidence': True,
                    'statusLabels': [], **details}

        other = card('A-2', 2)
        generic = card('새 안내 상품명', 5, statusLabels=['예약마감'])
        own = card('파쇄석5번 [4m×9m]', 5)
        dated = {'roomCards': [generic, other], 'strictRoomCards': True}
        original = self.manager.store.db.read_bytes()
        aliases = dict(self.manager.data['room_bindings'])

        class Source:
            def __init__(self, cards, stable=True):
                self.cards = cards
                self.stable = stable

            def get_price_snapshot(self, company_id):
                return url, {'url': url, 'listingStable': self.stable, 'roomCards': self.cards}

        picked, proof = self.manager._manual_source_recheck(entry, dated, Source([own, other]))
        result = core.analyze_entry_snapshot(entry, self.manager.entry_snapshot(entry, picked),
            core.normalize_words(core.DEFAULT_STATUS_WORDS), 'matched', '')
        self.assertEqual((result.status, result.matched_count, result.reserved_count), ('정상', 2, 1))
        self.assertEqual((proof['dated_matched'], proof['catalog_only']), (2, 0))
        self.assertEqual(self.manager._proposal(entry, picked, self.manager.store.entries()[1])['manual_missing'], [])

        no_dated_card = {**dated, 'roomCards': [other]}
        scoped, proof = self.manager._manual_source_recheck(entry, no_dated_card, Source([own, other]))
        result = core.analyze_entry_snapshot(entry, self.manager.entry_snapshot(entry, scoped), [], 'matched', '')
        self.assertEqual((result.matched_count, result.missing_count, result.reserved_count), (1, 1, 0))
        self.assertEqual((proof['catalog_only'], proof['dated_missing']), (1, 1))

        for source in (Source([card('파쇄석5번 [4m×9m]', 5, business=27182)]), Source([own], stable=False),
                       Source([own, card('파쇄석5 (4m*9m)', 6)])):
            scoped, proof = self.manager._manual_source_recheck(entry, dated, source)
            self.assertEqual(proof['dated_missing'], 1)
            self.assertEqual(scoped['manualSourceAliases'][entry_key(entry)], {'a-2': other['itemKey']})
        self.assertEqual(self.manager.store.db.read_bytes(), original)
        self.assertEqual(self.manager.data['room_bindings'], aliases)

    def test_collection_failure_after_apply_can_still_publish_manual_db(self):
        state = self.manager.state()
        edit = {**state['entries'][0], 'rooms': ['A-1'], 'room_authority': 'manual'}
        with patch.object(FakeCollector, 'get_snapshot', side_effect=RuntimeError('네이버 접근 제한')), patch.object(core, 'BrowserCollector', FakeCollector):
            response, progress = execute(FakeBridge(), self.manager, {'kind': 'apply', 'payload': {
                'revision': state['revision'], 'edits': [edit], 'collect_after': True, 'date': '2026-09-27'}})
        self.assertTrue(response['collection_failed'])
        self.assertEqual(progress['state'], 'issues')
        with tempfile.TemporaryDirectory() as folder:
            unpack(pack(self.manager), folder)
            restored = Manager(folder)
            self.assertEqual(restored.store.entries()[0][0].rooms, ['A-1'])
            self.assertTrue(restored.manual_rooms(restored.store.entries()[0][0]))
            row = restored.state()['entries'][0]
            self.assertFalse(row['changed'])
            self.assertFalse(row['result']['stale'])
            self.assertTrue(row['result']['status'].startswith('오류'))

    def test_unchanged_save_preserves_current_result(self):
        self.save()
        state = self.manager.state()
        key = state['entries'][0]['key']
        with patch.object(core, 'BrowserCollector', DatedFakeCollector):
            execute(FakeBridge(), self.manager, {'kind': 'collect', 'payload': {
                'keys': [key], 'revision': state['revision'], 'date': '2026-09-27'}})
        before = dict(self.manager.data['results'][key])
        self.save(region='지역 메모 변경')
        row = self.manager.state()['entries'][0]
        self.assertEqual(self.manager.data['results'][key], before)
        self.assertFalse(row['changed'])
        self.assertFalse(row['result']['stale'])
        self.save(price='70000')
        row = self.manager.state()['entries'][0]
        self.assertFalse(row['pending_collection'])
        self.assertFalse(row['result'].get('superseded'))
        self.assertFalse(row['result']['stale'])
        self.assertEqual(row['result']['checked_at'], before['checked_at'])
        self.assertEqual(self.manager.store.history(key)[-1]['revenue'], 70000)

    def test_old_changed_flag_with_completed_attempt_is_not_unsaved(self):
        self.test_missing_manual_room_is_unknown_not_zero_booking_success()
        key = self.manager.state()['entries'][0]['key']
        self.manager.store.meta['changed'] = [key]
        row = self.manager.state()['entries'][0]
        self.assertFalse(row['changed'])
        self.assertFalse(row['result']['stale'])
        self.save(rooms=row['rooms'])
        self.assertFalse(self.manager.state()['entries'][0]['pending_collection'])

    def test_priority_follows_rename_and_backups_keep_previous_policy(self):
        saved = self.save()
        old_key = saved['keys'][0]
        renamed = self.save(sheet_title='new title')
        self.assertNotIn(old_key, self.manager.store.meta['manual_rooms'])
        self.assertIn(renamed['keys'][0], self.manager.store.meta['manual_rooms'])
        self.assertTrue((Path(renamed['backup']) / 'catalog.json').exists())

    def test_manual_confirmation_does_not_count_one_card_as_two_rooms(self):
        self.save(rooms=['A-1', '캠핑 A-1'])
        state = self.manager.state()
        snapshot = ('', {'roomCards': [{'title': '캠핑 A-1', 'text': '캠핑 A-1 예약마감'}]})
        with patch.object(FakeCollector, 'get_snapshot', return_value=snapshot), patch.object(core, 'BrowserCollector', FakeCollector):
            _, progress = execute(FakeBridge(), self.manager, {'kind': 'collect', 'payload': {
                'keys': [state['entries'][0]['key']], 'revision': state['revision'], 'date': '2026-09-27'}})
        self.assertEqual(progress['state'], 'issues')
        self.assertIn('중복 집계', self.manager.state()['entries'][0]['result']['status'])

    def test_failed_transaction_restores_manual_policy_and_review_queue_with_db(self):
        import os
        before = self.manager.store.db.read_bytes()
        original = os.replace
        def fail_result(source, target):
            if Path(target) == self.manager.store.result:
                raise PermissionError('fixture file lock')
            return original(source, target)
        with patch('booking_store.os.replace', side_effect=fail_result), self.assertRaises(PermissionError):
            self.save(review_edit=True)
        self.assertEqual(before, self.manager.store.db.read_bytes())
        self.assertFalse(self.manager.store.meta.get('manual_rooms'))
        self.assertFalse(self.manager.store.meta.get('review_recollection_pending'))


if __name__ == '__main__':
    unittest.main()
