"""One bounded scripted worker step. No planner, provider, shell, or host controls."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Self

from room_context.client import (
    fetch_briefing,
    load_config,
    load_credential,
    read_regular,
)
from room_context.contract import (
    RoomContextError,
    actor_binding,
    canonical,
    digest_value,
    exact_object,
    identifier,
    strict_json,
)
from room_context.dispatcher import dispatch
from room_context.journal import Journal, _safe_path

from .client import (
    ERROR_STATUSES,
    REQUEST_LIMIT,
    LoopClient,
    LoopClientError,
    counter,
    validate_receipt,
    validate_request,
)

WORKER_CONTRACT = 'boswell.room-worker.local.v1'
MAX_HISTORY = 64
MAX_STATE_BYTES = 131072
STATE_FORMAT = 2


class WorkerError(ValueError):
    """Sanitized refusal. Unknown effect is never converted to no effect."""

    def __init__(self, code: str = 'WORKER_INVALID', *, unchanged: bool | None = None):
        super().__init__(code)
        self.code, self.unchanged = code, unchanged


def check(condition: Any, code: str = 'WORKER_INVALID') -> None:
    if not condition:
        raise WorkerError(code)


def _turn(value: Any) -> None:
    exact_object(value, ('id', 'generation', 'context_hash'))
    identifier(value['id'])
    counter(value['generation'], 1, 2)
    digest_value(value['context_hash'])


class WorkerJournal(Journal):
    """Reuse the common OS lock and atomic fsync writer in a separate private root."""

    pin: dict | None
    state: dict | None

    def __enter__(self) -> Self:
        try:
            return super().__enter__()
        except BaseException:
            # The common journal catches its own error types, not this subclass's.
            # Also release on interruption before the context manager is entered.
            self.__exit__(None, None, None)
            raise

    def _load_root(self) -> None:
        names = {path.name for path in self.root.iterdir()}
        check(names <= {'.room-context.lock', 'pin.json', 'worker.json'}, 'WORKER_JOURNAL_INVALID')
        self.pin, self.state = None, None
        if names == {'.room-context.lock'}:
            return
        check({'pin.json', 'worker.json'} <= names, 'WORKER_JOURNAL_INCOMPLETE')
        for name in ('pin.json', 'worker.json'):
            _safe_path(self.root / name)
        self.pin = strict_json(read_regular(self.root / 'pin.json', MAX_STATE_BYTES), maximum=MAX_STATE_BYTES)
        self.state = strict_json(read_regular(self.root / 'worker.json', MAX_STATE_BYTES), maximum=MAX_STATE_BYTES)
        if type(self.state) is dict and type(self.state.get('format')) is int and self.state['format'] == 1:
            exact_object(self.state, ('format', 'initialised', 'pending', 'claim', 'receipts'))
            # Upgrade the closed candidate format without losing a prior pending
            # request. Read-only status does not rewrite the on-disk journal.
            self.state = {**self.state, 'format': STATE_FORMAT, 'refusals': []}
        self._validate()

    def _validate(self) -> None:
        exact_object(self.pin, ('format', 'contract', 'origin', 'credential_fingerprint', 'room_id', 'run_id',
                                'participant_id', 'family', 'context_state_root', 'session_id', 'epoch', 'actor_binding'))
        check(type(self.pin['format']) is int and self.pin['format'] == 1 and self.pin['contract'] == WORKER_CONTRACT)
        for name in ('room_id', 'run_id', 'participant_id', 'session_id', 'epoch'):
            identifier(self.pin[name])
        digest_value(self.pin['credential_fingerprint'])
        check(self.pin['family'] in ('codex', 'claude'))
        if self.pin['actor_binding'] is not None:
            actor_binding(self.pin['actor_binding'])
        exact_object(self.state, ('format', 'initialised', 'pending', 'claim', 'receipts', 'refusals'))
        check(type(self.state['format']) is int and self.state['format'] == STATE_FORMAT and type(self.state['initialised']) is bool)
        check(not self.state['initialised'] or self.pin['actor_binding'] is not None)
        if self.state['claim'] is not None:
            _turn(self.state['claim'])
        pending = self.state['pending']
        if pending is not None:
            exact_object(pending, ('operation', 'request', 'turn'))
            self._bound_request(pending['operation'], pending['request'])
            if pending['turn'] is not None:
                _turn(pending['turn'])
            check((pending['operation'] == 'readiness') == (pending['turn'] is None))
        history = self.state['receipts']
        check(type(history) is list and len(history) <= MAX_HISTORY, 'WORKER_JOURNAL_FULL')
        refusals = self.state['refusals']
        check(type(refusals) is list and len(history) + len(refusals) <= MAX_HISTORY, 'WORKER_JOURNAL_FULL')
        keys = set()
        for entry in history:
            exact_object(entry, ('operation', 'request', 'receipt'))
            self._bound_request(entry['operation'], entry['request'])
            validate_receipt(entry['receipt'], entry['operation'], entry['request'])
            key = (entry['operation'], entry['request']['idempotency_key'])
            check(key not in keys)
            keys.add(key)
        refused_requests = set()
        for entry in refusals:
            exact_object(entry, ('operation', 'request', 'error', 'request_id', 'unchanged'))
            self._bound_request(entry['operation'], entry['request'])
            identifier(entry['request_id'])
            check(type(entry['error']) is str and entry['error'] in ERROR_STATUSES and entry['unchanged'] is True)
            check(entry['request_id'] not in refused_requests)
            refused_requests.add(entry['request_id'])

    def _bound_request(self, operation: str, request: dict) -> None:
        check(operation in ('readiness', 'claim', 'result'))
        validate_request(operation, request)
        check(request['session_id'] == self.pin['session_id'] and request['participant_id'] == self.pin['participant_id'])

    def open_worker(self, binding: dict, *, fresh: bool) -> None:
        if self.pin is None:
            check(fresh, 'WORKER_SESSION_REQUIRED')
            self.pin = {'format': 1, 'contract': WORKER_CONTRACT, **binding,
                        'session_id': str(uuid.uuid4()), 'epoch': str(uuid.uuid4()), 'actor_binding': None}
            self.state = {'format': STATE_FORMAT, 'initialised': False, 'pending': None, 'claim': None,
                          'receipts': [], 'refusals': []}
            self._write('pin.json', self.pin)  # A durable pin always precedes session state/effects.
            self.save()
        check(all(self.pin[name] == value for name, value in binding.items()), 'WORKER_BINDING_CHANGED')

    def save(self) -> None:
        self._validate()
        check(len(canonical(self.state)) <= MAX_STATE_BYTES, 'WORKER_JOURNAL_FULL')
        self._write('worker.json', self.state)

    def bind_actor(self, actor: dict) -> None:
        actor_binding(actor)
        check(self.pin['actor_binding'] is None or self.pin['actor_binding'] == actor, 'WORKER_BINDING_CHANGED')
        self.pin['actor_binding'] = actor
        self._write('pin.json', self.pin)

    def refuse_new_attempt(self, error: LoopClientError) -> None:
        """Durably record this new attempt's confirmed refusal, never acceptance.

        The caller must NOT use this for a previously pending request: a later
        rollback cannot prove whether an earlier unacknowledged POST committed.
        Atomic refusal persistence is the only step that clears this barrier.
        """
        check(error.unchanged is True and self.state['pending'] is not None)
        identifier(error.request_id)
        pending = self.state['pending']
        entry = {'operation': pending['operation'], 'request': pending['request'], 'error': error.code,
                 'request_id': error.request_id, 'unchanged': True}
        previous = self.state
        self.state = {**previous, 'pending': None, 'claim': None, 'refusals': [*previous['refusals'], entry]}
        try:
            self.save()
        except BaseException:
            self.state = previous
            raise

    def accept(self, response: dict) -> None:
        pending = self.state['pending']
        active_claim = True
        entry = {'operation': pending['operation'], 'request': pending['request'], 'receipt': response['receipt']}
        previous = next((item for item in self.state['receipts']
                         if item['operation'] == entry['operation'] and item['request']['idempotency_key'] == entry['request']['idempotency_key']), None)
        if previous is not None:
            check(previous == entry, 'WORKER_RECEIPT_CHANGED')
        else:
            check(len(self.state['receipts']) < MAX_HISTORY, 'WORKER_JOURNAL_FULL')
            self.state['receipts'].append(entry)
        if pending['operation'] == 'claim':
            check(response['receipt']['turn_id'] == pending['turn']['id']
                  and response['receipt']['generation'] == pending['turn']['generation'], 'WORKER_TURN_CHANGED')
            current = response['run']['turn']
            active_claim = (response['run']['state'] == 'running' and current is not None
                and current['status'] == 'claimed' and current['participant_id'] == self.pin['participant_id']
                and current['session_id'] == self.pin['session_id'] and current['id'] == pending['turn']['id']
                and current['generation'] == pending['turn']['generation']
                and current['context_hash'] == pending['turn']['context_hash']
                and datetime.fromisoformat(current['lease_expires_at'].replace('Z', '+00:00')) > datetime.now(timezone.utc))
            self.state['claim'] = pending['turn'] if active_claim else None
        self.state['pending'] = None
        self.save()
        check(active_claim, 'WORKER_TURN_CHANGED')  # Historical acceptance is not a current lease.


def _refresh(config_path: str, config: Any, credential: Any, journal: WorkerJournal,
             name: str, fetch: Callable) -> dict:
    checked = []

    def fetch_bound(current_config: Any, current_credential: Any, *, expected_actor: Any = None) -> dict:
        check(current_config == config and current_credential == credential, 'WORKER_BINDING_CHANGED')
        value = fetch(current_config, current_credential, expected_actor=expected_actor)
        if journal.pin['actor_binding'] is not None:
            check(value['actor_binding'] == journal.pin['actor_binding'], 'WORKER_BINDING_CHANGED')
        checked.append(value)
        return value

    event = {'hook_event_name': name, 'host_id': WORKER_CONTRACT, 'session_id': journal.pin['session_id'],
             'render_epoch': journal.pin['epoch'], 'source': 'startup',
             'fresh_session': name == 'SessionStart' and journal.pin['actor_binding'] is None}
    emitted = []
    result = dispatch(config_path, event, host_family=journal.pin['family'], emit=emitted.append, fetch=fetch_bound)
    # This scripted process consumes the common hook callback, not a model/provider.
    # No rule text or reader identity is printed or copied into the worker journal.
    check(result in ('quiet', 'emitted') and len(checked) == 1, 'WORKER_CONTEXT_UNAVAILABLE')
    return checked[0]


def _active(run: dict) -> None:
    check(run['state'] == 'running', 'WORKER_RUN_INACTIVE')
    check(datetime.fromisoformat(run['deadline'].replace('Z', '+00:00')) > datetime.now(timezone.utc), 'WORKER_RUN_EXPIRED')


def _seat(run: dict, pin: dict, actor: dict, *, vacant: bool = False) -> dict:
    seats = [seat for seat in run['seats'] if seat['participant_id'] == pin['participant_id']]
    check(len(seats) == 1, 'WORKER_SEAT_CHANGED')
    seat = seats[0]
    check(vacant and seat['principal_id'] is None and seat['membership_id'] is None
          or seat['principal_id'] == actor['principal_id'] and seat['membership_id'] == actor['membership_id'], 'WORKER_SEAT_CHANGED')
    return seat


def _key(kind: str, values: list) -> str:
    return kind + '-' + hashlib.sha256(canonical(values)).hexdigest()


def _prepare(operation: str, supplied: Any, response: dict, value: dict, journal: WorkerJournal) -> dict:
    pin, state, run = journal.pin, journal.state, response['run']
    pending = state['pending']
    if pending is not None:
        check(pending['operation'] == operation, 'WORKER_PENDING_REQUEST')
        if operation == 'result':
            check({name: pending['request'][name] for name in ('outcome', 'artifact')} == supplied, 'WORKER_RESULT_CHANGED')
        return pending  # Never rehash, reinterpret, or regenerate an unresolved request.
    base = {'participant_id': pin['participant_id'], 'session_id': pin['session_id']}
    turn = None
    if operation == 'result':
        check(state['claim'] is not None, 'WORKER_CLAIM_REQUIRED')
        previous = next((item for item in reversed(state['receipts']) if item['operation'] == 'result'
                         and item['request']['turn_id'] == state['claim']['id']
                         and item['request']['generation'] == state['claim']['generation']), None)
        if previous is not None:
            check({name: previous['request'][name] for name in ('outcome', 'artifact')} == supplied, 'WORKER_RESULT_CHANGED')
            return {'operation': operation, 'request': previous['request'], 'turn': dict(state['claim'])}
    _active(run)
    seat = _seat(run, pin, value['actor_binding'], vacant=operation == 'readiness')
    if operation == 'readiness':
        request = {**base, 'idempotency_key': _key('ready', [pin['session_id'], value['context_hash']]),
                   'context_hash': value['context_hash'], 'ready': True}
    elif operation == 'claim':
        current = run['turn']
        check(current is not None and current['participant_id'] == pin['participant_id']
              and current['status'] in ('offered', 'claimed'), 'WORKER_TURN_UNAVAILABLE')
        check(current['status'] != 'claimed' or current['session_id'] == pin['session_id'], 'WORKER_SESSION_CHANGED')
        check(seat['ready'] and seat['session_id'] == pin['session_id'] and seat['context_hash'] == value['context_hash'], 'WORKER_READINESS_REQUIRED')
        check(datetime.fromisoformat(current['lease_expires_at'].replace('Z', '+00:00')) > datetime.now(timezone.utc), 'WORKER_TURN_EXPIRED')
        turn = {'id': current['id'], 'generation': current['generation'], 'context_hash': value['context_hash']}
        request = {**base, 'idempotency_key': _key('claim', [pin['session_id'], current['id'], current['generation']])}
    else:
        current, claim = run['turn'], state['claim']
        check(current is not None and current['status'] == 'claimed' and current['participant_id'] == pin['participant_id']
              and current['session_id'] == pin['session_id'] and current['id'] == claim['id']
              and current['generation'] == claim['generation'], 'WORKER_TURN_CHANGED')
        check(value['context_hash'] == claim['context_hash'] == current['context_hash'], 'CONTEXT_CHANGED')
        check(datetime.fromisoformat(current['lease_expires_at'].replace('Z', '+00:00')) > datetime.now(timezone.utc), 'WORKER_TURN_EXPIRED')
        turn = dict(claim)
        request = {**base, 'idempotency_key': 'result-' + uuid.uuid4().hex, 'turn_id': claim['id'],
                   'generation': claim['generation'], 'context_hash': claim['context_hash'], **supplied}
    validate_request(operation, request)
    check(len(state['receipts']) + len(state['refusals']) < MAX_HISTORY, 'WORKER_JOURNAL_FULL')
    return {'operation': operation, 'request': request, 'turn': turn}


def step(config_path: str, worker_state: Path, *, family: str, run_id: str, participant_id: str,
         operation: str, supplied: dict | None = None, fetch: Callable = fetch_briefing,
         client_factory: Callable = LoopClient) -> dict:
    """Execute one explicit scripted step, with a durable request before any POST."""
    try:
        check(family in ('codex', 'claude') and operation in ('readiness', 'claim', 'result', 'status'))
        identifier(run_id)
        identifier(participant_id)
        if operation == 'result':
            exact_object(supplied, ('outcome', 'artifact'))
        else:
            check(supplied is None)
        _safe_path(Path(config_path))
        config = load_config(config_path)
        identifier(config.room_id)
        _safe_path(config.credential_file)
        credential = load_credential(config)
        root = Path(worker_state)
        _safe_path(root)
        check(root != config.state_root and root not in config.state_root.parents
              and config.state_root not in root.parents, 'WORKER_STATE_OVERLAP')
        binding = {'origin': config.origin, 'credential_fingerprint': credential.fingerprint,
                   'room_id': config.room_id, 'run_id': run_id, 'participant_id': participant_id,
                   'family': family, 'context_state_root': str(config.state_root)}
        with WorkerJournal(root) as journal:
            journal.open_worker(binding, fresh=operation == 'readiness')
            if not journal.state['initialised']:
                value = _refresh(config_path, config, credential, journal, 'SessionStart', fetch)
                journal.bind_actor(value['actor_binding'])
                journal.state['initialised'] = True
                journal.save()
            value = _refresh(config_path, config, credential, journal, 'UserPromptSubmit', fetch)
            actor = value['actor_binding']
            api = client_factory(config, credential, {'tenant_id': actor['tenant_id'], 'meeting_id': config.room_id,
                'run_id': run_id, 'principal_id': actor['principal_id'], 'membership_id': actor['membership_id']})
            response = api.send('read')
            if operation != 'status':
                recovering_unknown = journal.state['pending'] is not None
                pending = _prepare(operation, supplied, response, value, journal)
                _refresh(config_path, config, credential, journal, 'PreToolUse', fetch)
                journal.state['pending'] = pending
                journal.save()  # Even a timeout or process death retains the identical request/key.
                try:
                    response = api.send(operation, pending['request'])
                except LoopClientError as error:
                    if error.unchanged is True and not recovering_unknown:
                        journal.refuse_new_attempt(error)
                    raise  # Confirmed refusal remains blocked, never accepted.
                journal.accept(response)
            return {'contract': WORKER_CONTRACT, 'status': {'readiness': 'ready', 'claim': 'claimed', 'result': 'accepted', 'status': 'status'}[operation],
                    'session_id': journal.pin['session_id'], 'context_hash': value['context_hash'],
                    'run': {name: response['run'][name] for name in ('id', 'state', 'reason', 'version', 'attempts')},
                    'receipt': response['receipt'], 'pending': journal.state['pending'] is not None}
    except WorkerError:
        raise
    except LoopClientError as error:
        raise WorkerError(error.code, unchanged=error.unchanged) from error
    except (RoomContextError, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as error:
        raise WorkerError('WORKER_UNAVAILABLE') from error


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise WorkerError('WORKER_ARGUMENT_INVALID')


def main(argv: list[str] | None = None) -> int:
    """Metadata-only stdout; result input contains supplied references, never code."""
    try:
        parser = _Parser(description='Isolated scripted Boswell worker; no live model or host controls.', allow_abbrev=False)
        parser.add_argument('--config', required=True)
        parser.add_argument('--worker-state', required=True)
        parser.add_argument('--family', choices=('codex', 'claude'), required=True)
        parser.add_argument('--run-id', required=True)
        parser.add_argument('--participant-id', required=True)
        parser.add_argument('operation', choices=('readiness', 'claim', 'result', 'status'))
        args = parser.parse_args(argv)
        supplied = strict_json(sys.stdin.buffer.read(REQUEST_LIMIT + 1), maximum=REQUEST_LIMIT) if args.operation == 'result' else None
        value = step(args.config, Path(args.worker_state), family=args.family, run_id=args.run_id,
                     participant_id=args.participant_id, operation=args.operation, supplied=supplied)
        code = 0
    except (WorkerError, RoomContextError) as error:
        value = {'contract': WORKER_CONTRACT, 'status': 'blocked', 'code': getattr(error, 'code', 'WORKER_INVALID'),
                 'unchanged': getattr(error, 'unchanged', None)}
        code = 2
    sys.stdout.write(json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    return code
