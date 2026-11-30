"""Closed local loop transport. A receipt, not HTTP success, confirms an effect."""
from __future__ import annotations

import http.client
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from room_context.client import Config, Credential
from room_context.contract import (
    RoomContextError,
    canonical,
    digest_value,
    exact_object,
    identifier,
    strict_json,
    text_value,
    timestamp,
)

CONTRACT = 'boswell.room-loop.local.v1'
REQUEST_LIMIT = 8192
RESPONSE_LIMIT = 65536
MAX_COUNTER = 2**53 - 1
TIMEOUT = 5.0
LIMITS = {'max_attempts': 12, 'max_elapsed_seconds': 900, 'lease_seconds': 60, 'max_reassignments': 1}
OUTCOMES = {'continue', 'no_progress', 'needs_human', 'proposed_result'}
WORKER_OPERATIONS = {'read', 'readiness', 'claim', 'result'}
ERROR_STATUSES = {'LOOP_REQUEST_INVALID': 400, 'LOOP_CONTRACT_UNSUPPORTED': 406,
                  'LOOP_UNAVAILABLE': 503, 'SESSION_REQUIRED': 401, 'LOOP_FORBIDDEN': 403,
                  'ROOM_NOT_FOUND': 404, 'RUN_NOT_FOUND': 404, 'LOOP_CONFLICT': 409,
                  'CONTEXT_CHANGED': 409, 'SHARED_CORE_REQUIRED': 409, 'TURN_STALE': 409}


class LoopClientError(ValueError):
    """Fixed public code only; absent proof always leaves the effect uncertain."""

    def __init__(self, code: str = 'LOOP_RESPONSE_INVALID', *, unchanged: bool | None = None,
                 request_id: str | None = None):
        super().__init__(code)
        self.code, self.unchanged, self.request_id = code, unchanged, request_id


def require(condition: Any, code: str = 'LOOP_RESPONSE_INVALID') -> None:
    if not condition:
        raise LoopClientError(code)


def counter(value: Any, low: int = 0, high: int = MAX_COUNTER) -> None:
    require(type(value) is int and low <= value <= high)


def key_value(value: Any) -> None:
    require(type(value) is str and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value) is not None)


def bounded_text(value: Any, maximum: int) -> None:
    text_value(value, 1, maximum)
    require(bool(value.strip()) and not any(ord(char) < 32 and char not in '\n\t' for char in value))


def validate_artifact(value: Any) -> None:
    exact_object(value, ('artifact_kind', 'reason', 'blob_workspace_id', 'blob_hash', 'commit_workspace_id', 'commit_hash'))
    require(type(value['artifact_kind']) is str and value['artifact_kind'] in {'agenda', 'evidence', 'position', 'dissent', 'minutes'})
    bounded_text(value['reason'], 1000)
    require(not any(ord(char) < 32 or ord(char) == 127 for char in value['reason']))
    for kind in ('blob', 'commit'):
        identifier(value[kind + '_workspace_id'], nullable=True)
        digest_value(value[kind + '_hash'], nullable=True)
        require((value[kind + '_workspace_id'] is None) == (value[kind + '_hash'] is None))
    require((value['blob_hash'] is None) != (value['commit_hash'] is None))


def validate_request(operation: str, value: Any) -> bytes | None:
    """Workers cannot create, tick, control, ratify, or send arbitrary tools/URLs."""
    require(type(operation) is str and operation in WORKER_OPERATIONS, 'LOOP_REQUEST_INVALID')
    if operation == 'read':
        require(value is None, 'LOOP_REQUEST_INVALID')
        return None
    fields = {'idempotency_key', 'participant_id', 'session_id'}
    if operation == 'readiness':
        fields |= {'context_hash', 'ready'}
    elif operation == 'result':
        fields |= {'turn_id', 'generation', 'context_hash', 'outcome', 'artifact'}
    exact_object(value, fields)
    key_value(value['idempotency_key'])
    identifier(value['participant_id'])
    identifier(value['session_id'])
    if operation == 'readiness':
        digest_value(value['context_hash'])
        require(type(value['ready']) is bool)
    elif operation == 'result':
        identifier(value['turn_id'])
        counter(value['generation'], 1, 2)
        digest_value(value['context_hash'])
        require(type(value['outcome']) is str and value['outcome'] in OUTCOMES)
        if value['outcome'] == 'no_progress':
            require(value['artifact'] is None)
        else:
            validate_artifact(value['artifact'])
    raw = canonical(value)
    require(len(raw) <= REQUEST_LIMIT, 'LOOP_REQUEST_INVALID')
    return raw


def validate_run(value: Any) -> None:
    exact_object(value, ('id', 'state', 'reason', 'version', 'attempts', 'limits', 'created_at', 'deadline', 'next_participant_id', 'turn', 'seats'))
    identifier(value['id'])
    require(type(value['state']) is str and value['state'] in {'running', 'paused', 'stopped'})
    if value['reason'] is not None:
        bounded_text(value['reason'], 40)
    counter(value['version'], 1)
    exact_object(value['limits'], LIMITS)
    for name, ceiling in LIMITS.items():
        counter(value['limits'][name], 0 if name == 'max_reassignments' else 1, ceiling)
    require(value['limits']['lease_seconds'] <= value['limits']['max_elapsed_seconds'])
    counter(value['attempts'], 0, value['limits']['max_attempts'])
    timestamp(value['created_at'])
    timestamp(value['deadline'])
    require(type(value['seats']) is list and 1 <= len(value['seats']) <= 16)
    seats = set()
    for seat in value['seats']:
        exact_object(seat, ('participant_id', 'principal_id', 'membership_id', 'required', 'ready', 'session_id', 'context_hash'))
        identifier(seat['participant_id'])
        require(seat['participant_id'] not in seats)
        seats.add(seat['participant_id'])
        identifier(seat['principal_id'], nullable=True)
        identifier(seat['membership_id'], nullable=True)
        require((seat['principal_id'] is None) == (seat['membership_id'] is None))
        require(type(seat['required']) is bool and type(seat['ready']) is bool)
        identifier(seat['session_id'], nullable=True)
        digest_value(seat['context_hash'], nullable=True)
        require(not seat['ready'] or all(seat[name] is not None for name in ('principal_id', 'membership_id', 'session_id', 'context_hash')))
    identifier(value['next_participant_id'], nullable=True)
    require(value['next_participant_id'] is None or value['next_participant_id'] in seats)
    turn = value['turn']
    if turn is None:
        return
    exact_object(turn, ('id', 'participant_id', 'generation', 'status', 'session_id', 'context_hash', 'lease_expires_at', 'artifact_id', 'outcome'))
    identifier(turn['id'])
    require(type(turn['participant_id']) is str and turn['participant_id'] in seats)
    counter(turn['generation'], 1, 2)
    require(type(turn['status']) is str and turn['status'] in {'offered', 'claimed', 'completed', 'abandoned'})
    identifier(turn['session_id'], nullable=True)
    digest_value(turn['context_hash'], nullable=True)
    timestamp(turn['lease_expires_at'])
    identifier(turn['artifact_id'], nullable=True)
    require(turn['outcome'] is None or type(turn['outcome']) is str and turn['outcome'] in OUTCOMES)
    if turn['status'] in {'claimed', 'completed'}:
        require(turn['session_id'] is not None and turn['context_hash'] is not None)
    if turn['status'] == 'completed':
        require(turn['outcome'] is not None)
        require((turn['artifact_id'] is None) == (turn['outcome'] == 'no_progress'))
    else:
        require(turn['outcome'] is None and turn['artifact_id'] is None)


def validate_receipt(value: Any, operation: str, request: Any) -> None:
    if operation == 'read':
        require(value is None)
        return
    exact_object(value, ('operation', 'idempotency_key', 'sequence', 'turn_id', 'generation', 'artifact_id', 'outcome'))
    require(value['operation'] == operation and value['idempotency_key'] == request['idempotency_key'])
    key_value(value['idempotency_key'])
    counter(value['sequence'], 1)
    identifier(value['turn_id'], nullable=True)
    identifier(value['artifact_id'], nullable=True)
    if value['generation'] is not None:
        counter(value['generation'], 1, 2)
    require(value['outcome'] is None or type(value['outcome']) is str and value['outcome'] in OUTCOMES)
    if operation in {'claim', 'result'}:
        require(value['turn_id'] is not None and value['generation'] is not None)
    if operation == 'result':
        require(all(value[name] == request[name] for name in ('turn_id', 'generation')))
        normalized_duplicate = (request['outcome'] in {'continue', 'needs_human', 'proposed_result'}
            and request['artifact'] is not None and value['outcome'] == 'no_progress' and value['artifact_id'] is None)
        require(value['outcome'] == request['outcome'] or normalized_duplicate)
        require((value['artifact_id'] is None) == (value['outcome'] == 'no_progress'))
    else:
        require(value['artifact_id'] is None and value['outcome'] is None)


def validate_response(raw: bytes, *, status: int, headers: dict[str, str], binding: dict,
                      operation: str, request: Any) -> dict:
    value = strict_json(raw, maximum=RESPONSE_LIMIT)
    require(type(value) is dict)
    require(value.get('contract') == CONTRACT)
    identifier(value.get('request_id'))
    require(headers.get('x-request-id') == value['request_id'])
    if status != 200:
        exact_object(value, ('contract', 'request_id', 'error', 'unchanged'))
        require(type(value['error']) is str and ERROR_STATUSES.get(value['error']) == status)
        require(value['unchanged'] is True or status == 503 and value['unchanged'] is None)
        raise LoopClientError(value['error'], unchanged=value['unchanged'], request_id=value['request_id'])
    exact_object(value, ('contract', 'request_id', 'binding', 'run', 'receipt'))
    require(value['binding'] == binding)
    validate_run(value['run'])
    require(value['run']['id'] == binding['run_id'])
    validate_receipt(value['receipt'], operation, request)
    return value


@dataclass(frozen=True)
class LoopClient:
    """One request, fixed paths, no proxy/redirect, and no automatic retries."""

    config: Config
    credential: Credential
    binding: dict[str, str]

    def send(self, operation: str, request: dict | None = None) -> dict:
        connection = None
        try:
            body = validate_request(operation, request)
            exact_object(self.binding, ('tenant_id', 'meeting_id', 'run_id', 'principal_id', 'membership_id'))
            for value in self.binding.values():
                identifier(value)
            require(self.config.room_id == self.binding['meeting_id'], 'LOOP_BINDING_CHANGED')
            parsed = urlsplit(self.config.origin)
            host, port = parsed.hostname, parsed.port
            require(parsed.scheme == 'http' and host in {'127.0.0.1', '::1'} and type(port) is int and 1 <= port <= 65535)
            require(self.config.origin == 'http://' + ('[::1]' if host == '::1' else host) + ':' + str(port))
            path = '/v2/meetings/' + self.binding['meeting_id'] + '/runs/' + self.binding['run_id']
            if operation != 'read':
                path += '/' + {'readiness': 'readiness', 'claim': 'claims', 'result': 'results'}[operation]
            started = time.monotonic()
            connection = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
            connection.request('GET' if operation == 'read' else 'POST', path, body=body, headers={
                'Authorization': 'Bearer ' + self.credential.token, 'Content-Type': 'application/json',
                'Accept': 'application/json', 'Accept-Encoding': 'identity', 'Cache-Control': 'no-store',
                'X-Boswell-Loop-Contract': CONTRACT})
            response = connection.getresponse()
            headers = {}
            singletons = {'content-type', 'cache-control', 'x-request-id', 'content-length', 'content-encoding', 'transfer-encoding'}
            for name, value in response.getheaders():
                name = name.lower()
                require(name not in singletons or name not in headers)
                headers[name] = value
            require(headers.get('content-type', '').split(';', 1)[0].strip().lower() == 'application/json')
            require('no-store' in {piece.strip().lower() for piece in headers.get('cache-control', '').split(',')})
            require(headers.get('content-encoding', 'identity').lower() == 'identity')
            require('transfer-encoding' not in headers or headers['transfer-encoding'].lower() == 'chunked')
            if 'content-length' in headers:
                require(re.fullmatch(r'[0-9]+', headers['content-length']) is not None)
                require(int(headers['content-length']) <= RESPONSE_LIMIT and 'transfer-encoding' not in headers)
            raw = bytearray()
            while True:
                require(time.monotonic() - started <= TIMEOUT, 'LOOP_TRANSPORT_UNCERTAIN')
                chunk = response.read1(RESPONSE_LIMIT + 1 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
                require(len(raw) <= RESPONSE_LIMIT)
            require('content-length' not in headers or len(raw) == int(headers['content-length']))
            return validate_response(bytes(raw), status=response.status, headers=headers, binding=self.binding,
                                     operation=operation, request=request)
        except LoopClientError:
            raise
        except (RoomContextError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as error:
            raise LoopClientError() from error
        except (OSError, http.client.HTTPException) as error:
            raise LoopClientError('LOOP_TRANSPORT_UNCERTAIN') from error
        finally:
            if connection is not None:
                connection.close()
