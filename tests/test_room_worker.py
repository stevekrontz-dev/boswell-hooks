"""Real local journal and common Hooks policy, synthetic briefing/loop boundaries."""
from __future__ import annotations

import copy
import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from room_context_support import briefing, canonical, rehash
from test_room_worker_client import (
    ARTIFACT,
    BINDING,
    IDS,
    MEMBER,
    PRINCIPAL,
    REQUEST,
    ROOM,
    ROOT,
    RUN,
    SEAT,
    TENANT,
    TURN,
    result_request,
    sample,
)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / 'scripts/room_workers/worker.py').is_file(), 'Resumable room worker is absent')
        self.module = importlib.import_module('room_workers.worker')
        self.client = importlib.import_module('room_workers.client')
        self.context = importlib.import_module('room_context.contract')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.key = self.base / 'own.key'
        self.key.write_text('synthetic-own-worker-key', encoding='ascii')
        self.config = self.base / 'context.json'
        self.config.write_bytes(canonical({'candidate': self.context.CONTRACT, 'origin': 'http://127.0.0.1:18087',
            'credential_file': str(self.key), 'state_root': str(self.base / 'context-state'),
            'selection': {'mode': 'room', 'meeting_id': ROOM}}))
        self.worker_root = self.base / 'worker-state'
        self.value = briefing()
        self.value['actor_binding'].update(tenant_id=TENANT, principal_id=PRINCIPAL, membership_id=MEMBER)
        rules = self.value['rule_context']
        rules['shared_core']['tenant_id'] = TENANT
        rules['room'].update(id=ROOM)
        rules['room']['revision'].update(tenant_id=TENANT, meeting_id=ROOM)
        self.value['room_record'].update(id=ROOM, artifacts_path=f'/v2/meetings/{ROOM}/artifacts', events_path=f'/v2/meetings/{ROOM}/events')
        rehash(self.value)
        self.run = sample()['run']
        self.run['seats'][0].update(ready=False, session_id=None, context_hash=None)
        self.calls, self.events, self.receipts = [], [], {}
        self.effects = 0
        self.lose_next_result = False
        self.normalize_duplicate = False
        self.change_on_preaction = False
        self.fetch_count = 0

    def fetch(self, config, credential, *, expected_actor=None):
        self.fetch_count += 1
        return self.context.decode_and_validate(canonical(self.value), nonce=self.value['request_nonce'],
                                                room_id=config.room_id, expected_actor=expected_actor)

    def factory(self, config, credential, binding):
        self.assertEqual(binding, BINDING)
        test = self
        class API:
            def send(self, operation, request=None):
                return test.send(operation, request)
        return API()

    def send(self, operation, request):
        self.calls.append((operation, copy.deepcopy(request)))
        receipt = None
        if request is not None and request['idempotency_key'] in self.receipts:
            saved_request, receipt = self.receipts[request['idempotency_key']]
            self.assertEqual(request, saved_request, 'Receipt recovery changed the original request')
        elif operation != 'read':
            receipt = {'operation': operation, 'idempotency_key': request['idempotency_key'],
                       'sequence': len(self.receipts) + 1, 'turn_id': None, 'generation': None,
                       'artifact_id': None, 'outcome': None}
            if operation == 'readiness':
                self.run['seats'][0].update(ready=True, session_id=request['session_id'], context_hash=request['context_hash'])
            elif operation == 'claim':
                self.run['turn'].update(status='claimed', session_id=request['session_id'], context_hash=self.run['seats'][0]['context_hash'])
                receipt.update(turn_id=self.run['turn']['id'], generation=self.run['turn']['generation'])
            elif operation == 'result':
                outcome = 'no_progress' if self.normalize_duplicate else request['outcome']
                self.effects += not self.normalize_duplicate
                receipt.update(turn_id=request['turn_id'], generation=request['generation'], outcome=outcome,
                               artifact_id=None if outcome == 'no_progress' else ARTIFACT)
                self.run['turn'].update(status='completed', outcome=outcome, artifact_id=receipt['artifact_id'])
                if request['outcome'] in ('needs_human', 'proposed_result'):
                    self.run.update(state='paused', reason=request['outcome'])
                if not self.normalize_duplicate:
                    self.value['room_record']['evidence_digest'] = 'c' * 64
                    rehash(self.value)
            self.receipts[request['idempotency_key']] = (copy.deepcopy(request), copy.deepcopy(receipt))
            if operation == 'result' and self.lose_next_result:
                self.lose_next_result = False
                raise self.client.LoopClientError('LOOP_UNAVAILABLE', unchanged=None)
        value = {'contract': self.client.CONTRACT, 'request_id': REQUEST, 'binding': BINDING,
                 'run': copy.deepcopy(self.run), 'receipt': receipt}
        return self.client.validate_response(canonical(value), status=200, headers={'x-request-id': REQUEST},
                                             binding=BINDING, operation=operation, request=request)

    def step(self, operation, supplied=None, *, family='codex', participant=SEAT):
        return self.module.step(str(self.config), self.worker_root, family=family, run_id=RUN,
                                participant_id=participant, operation=operation, supplied=supplied,
                                fetch=self.fetch, client_factory=self.factory)

    def offer(self):
        self.run['turn'] = {'id': TURN, 'participant_id': SEAT, 'generation': 1, 'status': 'offered',
            'session_id': None, 'context_hash': None, 'lease_expires_at': '2030-01-01T00:01:00+00:00',
            'artifact_id': None, 'outcome': None}

    def claim(self):
        self.step('readiness')
        self.offer()
        return self.step('claim')

    def supplied(self):
        request = result_request()
        return {name: request[name] for name in ('outcome', 'artifact')}

    def test_fresh_readiness_uses_common_start_turn_preaction_and_pins_uuid_on_disk(self):
        result = self.step('readiness')
        self.assertEqual(result['status'], 'ready')
        self.context.identifier(result['session_id'])
        self.assertEqual(self.fetch_count, 3)
        state = json.loads((self.worker_root / 'worker.json').read_bytes())
        pin = json.loads((self.worker_root / 'pin.json').read_bytes())
        self.assertEqual(pin['session_id'], result['session_id'])
        self.assertTrue(state['initialised'])
        common_files = list((self.base / 'context-state').glob('*.json'))
        self.assertTrue(any(json.loads(path.read_bytes()).get('check_count') == 3 for path in common_files))
        self.assertNotIn('synthetic-own-worker-key', ''.join(path.read_text() for path in self.worker_root.glob('*.json')))

    def test_restart_reuses_uuid_and_does_not_repeat_structural_start(self):
        first = self.step('readiness')
        before = self.fetch_count
        second = self.step('readiness')
        self.assertEqual(first['session_id'], second['session_id'])
        self.assertEqual(self.fetch_count - before, 2)
        ready_requests = [request for operation, request in self.calls if operation == 'readiness']
        self.assertEqual(ready_requests[0], ready_requests[1])

    def test_claude_uses_same_common_policy_but_distinct_family_pin(self):
        self.assertEqual(self.step('readiness', family='claude')['status'], 'ready')
        with self.assertRaises(self.module.WorkerError):
            self.step('status', family='codex')

    def test_changed_credential_room_actor_participant_or_missing_state_never_rebinds(self):
        self.step('readiness')
        self.key.write_text('different-synthetic-key', encoding='ascii')
        with self.assertRaises(self.module.WorkerError):
            self.step('status')
        self.key.write_text('synthetic-own-worker-key', encoding='ascii')
        with self.assertRaises(self.module.WorkerError):
            self.step('status', participant=IDS[-1])
        self.value['actor_binding']['principal_id'] = IDS[-1]
        rehash(self.value)
        with self.assertRaises(self.module.WorkerError):
            self.step('status')
        (self.worker_root / 'worker.json').unlink()
        with self.assertRaises(self.module.WorkerError):
            self.step('readiness')

    def test_only_selected_ready_seat_can_claim_and_never_ticks(self):
        self.claim()
        self.assertEqual(self.run['turn']['status'], 'claimed')
        self.assertTrue({operation for operation, _ in self.calls} <= {'read', 'readiness', 'claim'})
        self.assertEqual(self.step('claim')['status'], 'claimed')

    def test_claim_requires_refreshed_readiness_after_context_changes(self):
        self.step('readiness')
        self.offer()
        self.value['room_record']['evidence_digest'] = 'b' * 64
        rehash(self.value)
        with self.assertRaises(self.module.WorkerError):
            self.step('claim')
        self.assertFalse(any(operation == 'claim' for operation, _ in self.calls))
        self.step('readiness')
        self.assertEqual(self.step('claim')['status'], 'claimed')

    def test_mid_turn_context_change_refuses_existing_supplied_result(self):
        self.claim()
        self.value['room_record']['evidence_digest'] = 'b' * 64
        rehash(self.value)
        with self.assertRaisesRegex(self.module.WorkerError, 'CONTEXT_CHANGED'):
            self.step('result', self.supplied())
        self.assertEqual(self.effects, 0)

    def test_unknown_result_is_persisted_before_send_and_recovered_identically_after_restart(self):
        self.claim()
        self.lose_next_result = True
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        pending = json.loads((self.worker_root / 'worker.json').read_bytes())['pending']
        self.assertEqual(pending['operation'], 'result')
        original = copy.deepcopy(pending['request'])
        self.assertEqual(self.effects, 1)
        self.assertNotEqual(self.value['context_hash'], original['context_hash'])
        answer = self.step('result', self.supplied())
        self.assertEqual(answer['status'], 'accepted')
        self.assertEqual(self.effects, 1)
        self.assertEqual([request for op, request in self.calls if op == 'result'], [original, original])
        self.assertIsNone(json.loads((self.worker_root / 'worker.json').read_bytes())['pending'])

    def test_duplicate_normalized_receipts_clear_pending_and_retry_without_another_attachment(self):
        for outcome in ('continue', 'needs_human', 'proposed_result'):
            with self.subTest(outcome=outcome):
                self.worker_root = self.base / ('normalized-' + outcome)
                self.run = sample()['run']
                self.calls, self.receipts, self.effects = [], {}, 0
                self.normalize_duplicate = True
                self.claim()
                supplied = {**self.supplied(), 'outcome': outcome}
                self.lose_next_result = True
                with self.assertRaises(self.module.WorkerError):
                    self.step('result', supplied)
                pending = json.loads((self.worker_root / 'worker.json').read_bytes())['pending']
                answer = self.step('result', supplied)
                self.assertEqual(answer['status'], 'accepted')
                self.assertEqual(answer['receipt']['outcome'], 'no_progress')
                self.assertIsNone(answer['receipt']['artifact_id'])
                self.assertEqual(answer['run']['state'], 'running' if outcome == 'continue' else 'paused')
                self.assertEqual(answer['run']['reason'], None if outcome == 'continue' else outcome)
                state = json.loads((self.worker_root / 'worker.json').read_bytes())
                self.assertIsNone(state['pending'])
                self.assertEqual(state['receipts'][-1]['receipt'], answer['receipt'])
                self.step('result', supplied)
                results = [request for operation, request in self.calls if operation == 'result']
                self.assertEqual(results, [pending['request']] * 3)
                self.assertEqual(self.effects, 0)

    def refuse(self, operation, *, code='CONTEXT_CHANGED', unchanged=True):
        original = self.send

        def refusing_send(current, request):
            if current == operation:
                self.calls.append((current, copy.deepcopy(request)))
                error = {'contract': self.client.CONTRACT, 'request_id': REQUEST,
                         'error': code, 'unchanged': unchanged}
                return self.client.validate_response(canonical(error), status=self.client.ERROR_STATUSES[code],
                    headers={'x-request-id': REQUEST}, binding=BINDING, operation=current, request=request)
            return original(current, request)

        self.send = refusing_send
        return original

    def test_new_confirmed_result_refusal_is_durable_blocked_and_allows_fresh_readiness(self):
        for code in ('CONTEXT_CHANGED', 'TURN_STALE'):
            with self.subTest(code=code):
                self.worker_root = self.base / ('refused-' + code)
                self.run = sample()['run']
                self.calls, self.receipts = [], {}
                self.claim()
                original = self.refuse('result', code=code)
                with self.assertRaisesRegex(self.module.WorkerError, code) as caught:
                    self.step('result', self.supplied())
                self.assertIs(caught.exception.unchanged, True)
                state = json.loads((self.worker_root / 'worker.json').read_bytes())
                self.assertIsNone(state['pending'])
                self.assertIsNone(state['claim'])
                refusal = state['refusals'][-1]
                self.assertEqual(refusal['error'], code)
                self.assertEqual(refusal['request_id'], REQUEST)
                self.assertEqual(refusal['operation'], 'result')
                self.assertIs(refusal['unchanged'], True)
                self.assertEqual(self.effects, 0)
                self.send = original
                self.assertEqual(self.step('readiness')['status'], 'ready')
                self.run['turn'].update(status='offered', generation=2)
                self.assertEqual(self.step('claim')['status'], 'claimed')

    def test_readiness_context_race_refusal_does_not_pin_an_unretryable_old_hash(self):
        original = self.refuse('readiness')
        with self.assertRaisesRegex(self.module.WorkerError, 'CONTEXT_CHANGED'):
            self.step('readiness')
        state = json.loads((self.worker_root / 'worker.json').read_bytes())
        self.assertIsNone(state['pending'])
        rejected = state['refusals'][-1]['request']
        self.value['room_record']['evidence_digest'] = 'd' * 64
        rehash(self.value)
        self.send = original
        self.assertEqual(self.step('readiness')['status'], 'ready')
        ready = [request for operation, request in self.calls if operation == 'readiness'][-1]
        self.assertNotEqual(ready['context_hash'], rejected['context_hash'])
        self.assertNotEqual(ready['idempotency_key'], rejected['idempotency_key'])

    def test_previously_unknown_result_survives_a_later_confirmed_replay_refusal(self):
        self.claim()
        self.lose_next_result = True
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        before = json.loads((self.worker_root / 'worker.json').read_bytes())
        original = self.refuse('result', code='LOOP_FORBIDDEN')
        with self.assertRaisesRegex(self.module.WorkerError, 'LOOP_FORBIDDEN'):
            self.step('result', self.supplied())
        after = json.loads((self.worker_root / 'worker.json').read_bytes())
        self.assertEqual(after['pending'], before['pending'])
        self.assertEqual(after.get('refusals', []), before.get('refusals', []))
        with self.assertRaisesRegex(self.module.WorkerError, 'WORKER_PENDING_REQUEST'):
            self.step('readiness')
        self.send = original
        self.assertEqual(self.step('result', self.supplied())['status'], 'accepted')
        self.assertEqual(self.effects, 1)

    def test_failure_persisting_confirmed_refusal_leaves_disk_pending_conservative(self):
        self.claim()
        self.refuse('result')
        original = self.module.WorkerJournal._write

        def fail_refusal(journal, name, value):
            if name == 'worker.json' and value.get('refusals'):
                raise OSError('synthetic persistence interruption')
            return original(journal, name, value)

        with mock.patch.object(self.module.WorkerJournal, '_write', fail_refusal), self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        state = json.loads((self.worker_root / 'worker.json').read_bytes())
        self.assertIsNotNone(state['pending'])
        self.assertEqual(state.get('refusals', []), [])
        with self.assertRaisesRegex(self.module.WorkerError, 'WORKER_PENDING_REQUEST'):
            self.step('readiness')

    def test_format_one_unknown_journal_stays_pinned_and_conservative(self):
        self.claim()
        self.lose_next_result = True
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        path = self.worker_root / 'worker.json'
        old = json.loads(path.read_bytes())
        old.update(format=1)
        old.pop('refusals', None)
        original = canonical(old)
        path.write_bytes(original)
        pin = (self.worker_root / 'pin.json').read_bytes()
        self.assertTrue(self.step('status')['pending'])
        self.assertEqual(path.read_bytes(), original, 'Read-only status rewrote the old journal')
        with self.assertRaisesRegex(self.module.WorkerError, 'WORKER_PENDING_REQUEST'):
            self.step('readiness')
        self.assertEqual(self.step('result', self.supplied())['status'], 'accepted')
        upgraded = json.loads(path.read_bytes())
        self.assertEqual(upgraded['format'], 2)
        self.assertIsNone(upgraded['pending'])
        self.assertEqual(upgraded['refusals'], [])
        self.assertEqual((self.worker_root / 'pin.json').read_bytes(), pin)
        self.assertEqual(self.effects, 1)

    def test_malformed_or_wrong_session_refusal_records_fail_closed_before_http(self):
        self.claim()
        self.refuse('result')
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        path = self.worker_root / 'worker.json'
        original = json.loads(path.read_bytes())
        variations = [lambda entry: entry.update(unchanged=None),
                      lambda entry: entry.update(private='unrecognized'),
                      lambda entry: entry.update(error='invented'),
                      lambda entry: entry.update(request_id='invalid'),
                      lambda entry: entry['request'].update(session_id=IDS[-1])]
        for change in variations:
            invalid = copy.deepcopy(original)
            change(invalid['refusals'][0])
            path.write_bytes(canonical(invalid))
            start = len(self.calls)
            with self.assertRaises(self.module.WorkerError):
                self.step('status')
            self.assertEqual(len(self.calls), start)
        path.write_bytes(canonical(original))

    def test_uncorrelated_claim_of_unchanged_cannot_clear_new_pending(self):
        self.claim()
        original = self.send

        def uncorrelated(operation, request):
            if operation == 'result':
                raise self.client.LoopClientError('CONTEXT_CHANGED', unchanged=True)
            return original(operation, request)

        self.send = uncorrelated
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        state = json.loads((self.worker_root / 'worker.json').read_bytes())
        self.assertIsNotNone(state['pending'])
        self.assertEqual(state['refusals'], [])

    def test_actual_offline_process_restart_distinguishes_confirmed_from_unknown_refusal(self):
        script = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_room_worker import WorkerTests
test = WorkerTests(methodName='runTest')
test.setUp()
try:
    test.config = Path(sys.argv[2])
    test.worker_root = Path(sys.argv[3])
    try:
        value = test.step('readiness')
        status = value['status']
    except test.module.WorkerError as error:
        status = error.code
    state = json.loads((test.worker_root / 'worker.json').read_bytes())
    print(json.dumps({'status': status, 'pending': state['pending'] is not None,
                      'refusals': len(state.get('refusals', []))}))
finally:
    test.doCleanups()
"""
        for unchanged in (True, None):
            with self.subTest(unchanged=unchanged):
                self.worker_root = self.base / ('restart-' + str(unchanged))
                self.run = sample()['run']
                self.receipts = {}
                self.claim()
                original = self.refuse('result', code='LOOP_UNAVAILABLE', unchanged=unchanged)
                with self.assertRaises(self.module.WorkerError):
                    self.step('result', self.supplied())
                self.send = original
                process = subprocess.run([sys.executable, '-B', '-c', script, str(ROOT / 'tests'),
                    str(self.config), str(self.worker_root)], capture_output=True, timeout=15, check=False)
                self.assertEqual(process.returncode, 0, process.stderr.decode())
                self.assertEqual(json.loads(process.stdout), {
                    'status': 'ready' if unchanged else 'WORKER_PENDING_REQUEST',
                    'pending': not unchanged, 'refusals': 1 if unchanged else 0})

    def test_changed_result_cannot_replace_unknown_request_or_repeat_committed_effect(self):
        self.claim()
        self.lose_next_result = True
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        changed = self.supplied()
        changed['artifact']['blob_hash'] = 'd' * 64
        with self.assertRaises(self.module.WorkerError):
            self.step('result', changed)
        self.assertEqual(self.effects, 1)
        self.step('result', self.supplied())
        self.step('result', self.supplied())
        self.assertEqual(self.effects, 1)

    def test_paused_stopped_closed_or_foreign_seat_cannot_submit_new_work(self):
        self.claim()
        for state in ('paused', 'stopped'):
            self.run['state'] = state
            with self.subTest(state=state), self.assertRaises(self.module.WorkerError):
                self.step('result', self.supplied())
        self.run['state'] = 'running'
        self.run['turn']['participant_id'] = IDS[-1]
        with self.assertRaises((self.module.WorkerError, self.client.LoopClientError)):
            self.step('result', self.supplied())
        self.run['turn']['participant_id'] = SEAT
        self.value['rule_context']['room'].update(status='closed', active=False)
        self.value['rule_context']['effective_working_settings'] = self.value['rule_context']['shared_core']['working_defaults']
        rehash(self.value)
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        self.assertEqual(self.effects, 0)

    def test_unknown_supplied_keys_and_first_claim_are_rejected_before_any_effect(self):
        with self.assertRaises(self.module.WorkerError):
            self.step('claim')
        self.assertEqual(self.calls, [])
        self.claim()
        with self.assertRaises(self.module.WorkerError):
            self.step('result', {**self.supplied(), 'shell': 'never execute'})
        self.assertEqual(self.effects, 0)

    def test_cli_unknown_operation_has_fixed_failure_and_never_loads_credentials(self):
        entry = ROOT / 'scripts/room_worker.py'
        self.assertTrue(entry.is_file(), 'One-step worker CLI is absent')
        result = subprocess.run([sys.executable, '-B', str(entry), '--config', str(self.base / 'absent'),
            '--worker-state', str(self.worker_root), '--family', 'codex', '--run-id', RUN,
            '--participant-id', SEAT, 'shell'], input=b'{}', capture_output=True, timeout=10, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.worker_root.exists())
        self.assertNotIn(b'synthetic-own-worker-key', result.stdout + result.stderr)

    def test_malformed_worker_journal_releases_os_lock_before_raising(self):
        self.step('readiness')
        (self.worker_root / 'worker.json').unlink()
        journal = self.module.WorkerJournal(self.worker_root)
        try:
            with self.assertRaises(self.module.WorkerError):
                journal.__enter__()
            self.assertIsNone(journal.lock, 'Failed journal entry leaked its OS lock handle')
        finally:
            journal.__exit__(None, None, None)

    def test_change_at_preaction_fails_before_post_even_after_a_valid_turn(self):
        self.claim()
        original_fetch = self.fetch
        checks = 0
        def changing_fetch(config, credential, *, expected_actor=None):
            nonlocal checks
            checks += 1
            if checks == 2:
                self.value['room_record']['evidence_digest'] = 'd' * 64
                rehash(self.value)
            return original_fetch(config, credential, expected_actor=expected_actor)
        self.fetch = changing_fetch
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        self.assertEqual(self.effects, 0)
        self.assertIsNone(json.loads((self.worker_root / 'worker.json').read_bytes())['pending'])

    def test_request_is_durable_before_the_first_result_byte_can_be_sent(self):
        self.claim()
        original_send = self.send
        def inspecting_send(operation, request):
            if operation == 'result':
                pending = json.loads((self.worker_root / 'worker.json').read_bytes())['pending']
                self.assertEqual(pending['operation'], operation)
                self.assertEqual(pending['request'], request)
            return original_send(operation, request)
        self.send = inspecting_send
        self.assertEqual(self.step('result', self.supplied())['status'], 'accepted')

    def test_readonly_status_never_submits_or_erases_a_pending_result(self):
        self.claim()
        self.lose_next_result = True
        with self.assertRaises(self.module.WorkerError):
            self.step('result', self.supplied())
        before = (self.worker_root / 'worker.json').read_bytes()
        start = len(self.calls)
        result = self.step('status')
        self.assertTrue(result['pending'])
        self.assertEqual([operation for operation, _ in self.calls[start:]], ['read'])
        self.assertEqual((self.worker_root / 'worker.json').read_bytes(), before)

    def test_actual_offline_subprocess_restart_reuses_session_without_second_start(self):
        script = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_room_worker import WorkerTests
test = WorkerTests(methodName='runTest')
test.setUp()
try:
    test.config = Path(sys.argv[2])
    test.worker_root = Path(sys.argv[3])
    result = test.step('readiness')
    print(json.dumps({'session_id': result['session_id'], 'checks': test.fetch_count}))
finally:
    test.doCleanups()
"""
        outputs = []
        for _ in range(2):
            process = subprocess.run([sys.executable, '-B', '-c', script, str(ROOT / 'tests'),
                str(self.config), str(self.worker_root)], capture_output=True, timeout=15, check=False)
            self.assertEqual(process.returncode, 0, process.stderr.decode())
            outputs.append(json.loads(process.stdout))
        self.assertEqual(outputs[0]['session_id'], outputs[1]['session_id'])
        self.assertEqual([value['checks'] for value in outputs], [3, 2])

    def test_historical_claim_receipt_never_reports_a_current_actionable_lease(self):
        self.step('readiness')
        self.offer()
        original_send = self.send
        lose = True
        def lose_claim(operation, request):
            nonlocal lose
            response = original_send(operation, request)
            if operation == 'claim' and lose:
                lose = False
                raise self.client.LoopClientError('LOOP_UNAVAILABLE', unchanged=None)
            return response
        self.send = lose_claim
        with self.assertRaises(self.module.WorkerError):
            self.step('claim')
        self.run['turn']['status'] = 'abandoned'
        with self.assertRaisesRegex(self.module.WorkerError, 'WORKER_TURN_CHANGED'):
            self.step('claim')
        state = json.loads((self.worker_root / 'worker.json').read_bytes())
        self.assertIsNone(state['pending'])
        self.assertIsNone(state['claim'])
        self.assertTrue(any(entry['operation'] == 'claim' for entry in state['receipts']))


if __name__ == '__main__':
    unittest.main()
