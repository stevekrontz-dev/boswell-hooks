"""Offline closed-wire tests. HTTP is intercepted below the real transport."""
from __future__ import annotations

import copy
import importlib
import json
import random
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
IDS = [f'00000000-0000-4000-8000-{number:012d}' for number in range(1, 20)]
TENANT, ROOM, RUN, PRINCIPAL, MEMBER, SEAT, SESSION, TURN, REQUEST, ARTIFACT = IDS[:10]
HASH = 'a' * 64
BINDING = {'tenant_id': TENANT, 'meeting_id': ROOM, 'run_id': RUN,
           'principal_id': PRINCIPAL, 'membership_id': MEMBER}
LIMITS = {'max_attempts': 12, 'max_elapsed_seconds': 900, 'lease_seconds': 60, 'max_reassignments': 1}


def sample(operation='read', request=None):
    turn = None
    if operation in ('claim', 'result'):
        turn = {'id': TURN, 'participant_id': SEAT, 'generation': 1,
                'status': 'claimed' if operation == 'claim' else 'completed',
                'session_id': SESSION, 'context_hash': HASH,
                'lease_expires_at': '2030-01-01T00:01:00+00:00',
                'artifact_id': ARTIFACT if operation == 'result' else None,
                'outcome': 'continue' if operation == 'result' else None}
    receipt = None if operation == 'read' else {
        'operation': operation, 'idempotency_key': request['idempotency_key'], 'sequence': 1,
        'turn_id': TURN if turn else None, 'generation': 1 if turn else None,
        'artifact_id': ARTIFACT if operation == 'result' else None,
        'outcome': 'continue' if operation == 'result' else None}
    return {'contract': 'boswell.room-loop.local.v1', 'request_id': REQUEST, 'binding': copy.deepcopy(BINDING),
            'run': {'id': RUN, 'state': 'running', 'reason': None, 'version': 1, 'attempts': 1 if turn else 0,
                    'limits': dict(LIMITS), 'created_at': '2030-01-01T00:00:00+00:00',
                    'deadline': '2030-01-01T00:15:00+00:00', 'next_participant_id': SEAT, 'turn': turn,
                    'seats': [{'participant_id': SEAT, 'principal_id': PRINCIPAL, 'membership_id': MEMBER,
                               'required': True, 'ready': True, 'session_id': SESSION, 'context_hash': HASH}]},
            'receipt': receipt}


def result_request():
    return {'idempotency_key': 'result-1', 'participant_id': SEAT, 'session_id': SESSION,
            'turn_id': TURN, 'generation': 1, 'context_hash': HASH, 'outcome': 'continue',
            'artifact': {'artifact_kind': 'position', 'reason': 'Synthetic supplied reference',
                         'blob_workspace_id': TENANT, 'blob_hash': 'b' * 64,
                         'commit_workspace_id': None, 'commit_hash': None}}


def headers(raw):
    return [('Content-Type', 'application/json'), ('Cache-Control', 'no-store'),
            ('X-Request-ID', REQUEST), ('Content-Length', str(len(raw)))]


class Response:
    def __init__(self, raw, *, status=200, response_headers=None):
        self.raw, self.status = raw, status
        self.response_headers = headers(raw) if response_headers is None else response_headers

    def getheaders(self):
        return self.response_headers

    def read1(self, size):
        chunk, self.raw = self.raw[:size], self.raw[size:]
        return chunk


class Connection:
    def __init__(self, response):
        self.response = response
        self.calls, self.closed = [], False

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class WorkerClientTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / 'scripts/room_workers/client.py').is_file(), 'Closed worker client is absent')
        self.module = importlib.import_module('room_workers.client')
        from room_context.client import Config, Credential
        self.config = Config('http://127.0.0.1:18087', ROOT / 'unused-credential', ROOT / 'unused-state', ROOM)
        self.credential = Credential('synthetic-never-sent-on-network', HASH)

    def exchange(self, operation='read', request=None, *, value=None, raw=None, response_headers=None, status=200):
        raw = json.dumps(sample(operation, request) if value is None else value).encode() if raw is None else raw
        connection = Connection(Response(raw, status=status, response_headers=response_headers))
        with mock.patch.object(self.module.http.client, 'HTTPConnection', return_value=connection) as constructor:
            answer = self.module.LoopClient(self.config, self.credential, BINDING).send(operation, request)
        return answer, connection, constructor

    def test_read_uses_fixed_loopback_origin_and_closed_correlated_response(self):
        value, connection, constructor = self.exchange()
        self.assertEqual(value['binding'], BINDING)
        self.assertEqual(constructor.call_args.args, ('127.0.0.1', 18087))
        self.assertEqual(connection.calls[0][0], ('GET', f'/v2/meetings/{ROOM}/runs/{RUN}'))
        self.assertEqual(connection.calls[0][1]['headers']['X-Boswell-Loop-Contract'], 'boswell.room-loop.local.v1')
        self.assertTrue(connection.closed)

    def test_result_request_is_exact_and_receipt_is_not_http_success_alone(self):
        request = result_request()
        value, connection, _ = self.exchange('result', request)
        self.assertEqual(json.loads(connection.calls[0][1]['body']), request)
        self.assertEqual(value['receipt']['idempotency_key'], request['idempotency_key'])
        for mutation in ('missing', 'key', 'operation', 'turn', 'generation', 'outcome', 'artifact'):
            value = sample('result', request)
            if mutation == 'missing':
                value['receipt'] = None
            else:
                key = {'key': 'idempotency_key', 'turn': 'turn_id', 'artifact': 'artifact_id'}.get(mutation, mutation)
                value['receipt'][key] = {'key': 'other', 'operation': 'claim', 'turn': IDS[-1],
                                         'generation': 2, 'outcome': 'no_progress', 'artifact': None}[mutation]
            with self.subTest(mutation=mutation), self.assertRaises(self.module.LoopClientError):
                self.exchange('result', request, value=value)

    def test_historical_result_receipt_may_outlive_current_turn(self):
        request = result_request()
        value = sample('result', request)
        value['run']['turn'] = None
        self.assertEqual(self.exchange('result', request, value=value)[0]['receipt']['turn_id'], TURN)

    def test_duplicate_artifact_receipt_explicitly_normalizes_all_three_requested_outcomes(self):
        for outcome in ('continue', 'needs_human', 'proposed_result'):
            request = {**result_request(), 'outcome': outcome}
            value = sample('result', request)
            value['receipt'].update(outcome='no_progress', artifact_id=None)
            value['run']['turn'].update(outcome='no_progress', artifact_id=None)
            if outcome != 'continue':
                value['run'].update(state='paused', reason=outcome)
            with self.subTest(outcome=outcome):
                accepted = self.exchange('result', request, value=value)[0]
                self.assertEqual(accepted['receipt']['outcome'], 'no_progress')
                self.assertIsNone(accepted['receipt']['artifact_id'])
                self.assertEqual(accepted['run']['state'], 'running' if outcome == 'continue' else 'paused')
                # An authorized historical receipt survives a subsequent host
                # transition; it is not an assertion about today's current turn.
                value['run'].update(state='stopped', reason='host_stop', turn=None)
                self.assertEqual(self.exchange('result', request, value=value)[0]['receipt'], accepted['receipt'])

    def test_artifact_reason_rejects_every_ascii_control_before_transport(self):
        for control in (chr(value) for value in (*range(32), 127)):
            request = result_request()
            request['artifact']['reason'] = 'synthetic' + control + 'reason'
            with self.subTest(control=ord(control)), mock.patch.object(self.module.http.client, 'HTTPConnection') as network:
                with self.assertRaises(self.module.LoopClientError):
                    self.module.LoopClient(self.config, self.credential, BINDING).send('result', request)
                network.assert_not_called()

    def test_duplicate_normalization_keeps_exact_key_turn_generation_and_null_artifact(self):
        for name, wrong in (('idempotency_key', 'wrong'), ('turn_id', IDS[-1]), ('generation', 2), ('artifact_id', ARTIFACT)):
            request = result_request()
            value = sample('result', request)
            value['receipt'].update(outcome='no_progress', artifact_id=None)
            value['run']['turn'].update(outcome='no_progress', artifact_id=None)
            value['receipt'][name] = wrong
            with self.subTest(name=name), self.assertRaises(self.module.LoopClientError):
                self.exchange('result', request, value=value)

    def test_vacant_seat_allows_paired_null_identity_only_while_not_ready(self):
        value = sample()
        seat = value['run']['seats'][0]
        seat.update(principal_id=None, membership_id=None, ready=False, session_id=None, context_hash=None)
        self.exchange(value=value)
        for mutation in ('half', 'ready'):
            invalid = copy.deepcopy(value)
            invalid['run']['seats'][0]['principal_id' if mutation == 'half' else 'ready'] = PRINCIPAL if mutation == 'half' else True
            with self.subTest(mutation=mutation), self.assertRaises(self.module.LoopClientError):
                self.exchange(value=invalid)

    def test_binding_shape_counters_states_and_duplicate_seats_fail_closed(self):
        mutations = [lambda v: v.update(private='not allowed'),
                     lambda v: v['binding'].update(tenant_id=IDS[-1]),
                     lambda v: v['run'].update(version=2**53),
                     lambda v: v['run'].update(version=True),
                     lambda v: v['run'].update(state='invented'),
                     lambda v: v['run']['limits'].update(max_attempts=13),
                     lambda v: v['run']['seats'].append(copy.deepcopy(v['run']['seats'][0])),
                     lambda v: v['run'].update(created_at='2030-01-01 00:00:00')]
        for index, mutate in enumerate(mutations):
            value = sample()
            mutate(value)
            with self.subTest(index=index), self.assertRaises(self.module.LoopClientError):
                self.exchange(value=value)

    def test_duplicate_nonfinite_deep_oversized_or_nonjson_wire_is_refused(self):
        for raw in (b'{"contract":1,"contract":2}', b'{"value":NaN}', b'[]', b'private raw text',
                    b' ' * 65537, b'[' * 70 + b'0' + b']' * 70):
            with self.subTest(length=len(raw)), self.assertRaises(self.module.LoopClientError):
                self.exchange(raw=raw)

    def test_headers_and_redirects_cannot_bypass_wire_validation(self):
        raw = json.dumps(sample()).encode()
        variations = [headers(raw) + [('X-Request-ID', REQUEST)],
                      [('Content-Type', 'application/json'), ('Cache-Control', 'public'), ('X-Request-ID', REQUEST)],
                      headers(raw) + [('Content-Encoding', 'gzip')],
                      [(k, IDS[-1] if k == 'X-Request-ID' else v) for k, v in headers(raw)],
                      headers(raw) + [('Transfer-Encoding', 'chunked')]]
        for response_headers in variations:
            with self.subTest(headers=response_headers), self.assertRaises(self.module.LoopClientError):
                self.exchange(raw=raw, response_headers=response_headers)
        with self.assertRaises(self.module.LoopClientError):
            self.exchange(raw=raw, status=302)

    def test_unsupported_operations_unknown_fields_and_artifact_tools_never_reach_transport(self):
        requests = [('create', {}), ('tick', {}), ('control', {}), ('https://elsewhere.invalid', {}),
                    ('result', {**result_request(), 'command': 'do-not-execute'}),
                    ('result', {**result_request(), 'outcome': 'no_progress'}),
                    ('result', {**result_request(), 'generation': True})]
        for operation, request in requests:
            with self.subTest(operation=operation), mock.patch.object(self.module.http.client, 'HTTPConnection') as network:
                with self.assertRaises(self.module.LoopClientError):
                    self.module.LoopClient(self.config, self.credential, BINDING).send(operation, request)
                network.assert_not_called()

    def test_directly_constructed_unpinned_origin_never_reaches_transport(self):
        from dataclasses import replace
        for origin in ('https://127.0.0.1:18087', 'http://localhost:18087', 'http://127.0.0.1:18087/path',
                       'http://127.0.0.1:18087?x=1', 'http://user@127.0.0.1:18087', 'http://192.0.2.1:18087'):
            with self.subTest(origin=origin), mock.patch.object(self.module.http.client, 'HTTPConnection') as network:
                with self.assertRaises(self.module.LoopClientError):
                    self.module.LoopClient(replace(self.config, origin=origin), self.credential, BINDING).send('read')
                network.assert_not_called()

    def test_uncertain_commit_is_distinct_from_confirmed_rollback_and_never_retried_automatically(self):
        for unchanged in (True, None):
            value = {'contract': 'boswell.room-loop.local.v1', 'request_id': REQUEST,
                     'error': 'LOOP_UNAVAILABLE', 'unchanged': unchanged}
            with self.subTest(unchanged=unchanged), self.assertRaises(self.module.LoopClientError) as raised:
                self.exchange('result', result_request(), value=value, status=503)
            self.assertIs(raised.exception.unchanged, unchanged)
            self.assertEqual(str(raised.exception), 'LOOP_UNAVAILABLE')
            self.assertEqual(raised.exception.request_id, REQUEST)

    def test_uncompleted_turn_cannot_claim_a_finished_outcome_or_artifact(self):
        request = {'idempotency_key': 'claim-1', 'participant_id': SEAT, 'session_id': SESSION}
        for name, replacement in (('artifact_id', ARTIFACT), ('outcome', 'continue')):
            value = sample('claim', request)
            value['run']['turn'][name] = replacement
            with self.subTest(name=name), self.assertRaises(self.module.LoopClientError):
                self.exchange('claim', request, value=value)

    def test_seeded_closed_object_mutations_are_never_accepted(self):
        generator = random.Random(9029)
        paths = [(), ('binding',), ('run',), ('run', 'limits'), ('run', 'turn'),
                 ('run', 'seats', 0), ('receipt',)]
        request = result_request()
        for iteration in range(140):
            value = sample('result', request)
            path = generator.choice(paths)
            target = value
            for component in path:
                target = target[component]
            target['unexpected_' + str(iteration)] = generator.choice([None, True, 0, '', [], {}])
            with self.subTest(iteration=iteration, path=path), self.assertRaises(self.module.LoopClientError):
                self.exchange('result', request, value=value)


if __name__ == '__main__':
    unittest.main()
