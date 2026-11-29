"""Transcript capture is incremental, bounded per call, and still fail-closed on identity."""
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]/'scripts'))
import codex_config
import session_state
import tenant_binding
import transcript_monitor
import transcript_spool


@pytest.fixture
def identity(tmp_path, monkeypatch):
    import boswell_client
    monkeypatch.setattr(boswell_client, '_BOUND_HEADERS', None)
    monkeypatch.setattr(boswell_client, '_BOUND_IDENTITY', None)
    monkeypatch.setenv('BOSWELL_TENANT', '')
    monkeypatch.setenv('BOSWELL_API_KEY', 'test-tenant-A')
    monkeypatch.setattr(codex_config, 'DEFAULT_TENANT_FILE', tmp_path/'default')
    monkeypatch.setattr(codex_config, 'HOOK_KEY_FILE', tmp_path/'key')
    monkeypatch.setattr(codex_config, 'TENANT_PROFILE_ROOT', tmp_path/'profiles')
    monkeypatch.setattr(session_state, 'STATE_ROOT', tmp_path/'sessions')
    monkeypatch.setattr(transcript_spool, 'QUEUE_PATH', tmp_path/'raw-queue.json')
    monkeypatch.setattr(transcript_spool, 'ARCHIVE_ROOT', tmp_path/'archive')
    monkeypatch.setattr(transcript_monitor, 'STATE_FILE', tmp_path/'legacy-state.json')
    monkeypatch.setattr(transcript_monitor, 'ARCHIVE_ROOT', tmp_path/'legacy-archive')
    tenant_binding.bind_session({'session_id': 'A'}, create=True)
    return tmp_path


def line(sid='A', i=0, pad=60):
    return json.dumps({'type': 'user', 'sessionId': sid, 'i': i, 'pad': 'x'*pad}) + '\n'


def write(path, text, mode='w'):
    with open(path, mode, encoding='utf-8', newline='') as out:
        out.write(text)


def event(source, sid='A'):
    return {'session_id': sid, 'transcript_path': str(source), 'client': 'claude'}


def drain(source, limit=100):
    cards = []
    for _ in range(limit):
        card = transcript_spool.capture(event(source), 'heartbeat')
        cards.append(card)
        if card['complete']:
            return cards
    raise AssertionError('capture never caught up')


def test_transcript_past_whole_file_bound_is_captured(identity, monkeypatch):
    # The 2026-11-28 failure: an 867 MB session could never pass the 128 MB
    # whole-file identity bound. Capture must not be subject to file size.
    monkeypatch.setattr(tenant_binding, 'MAX_SCAN_BYTES', 1000)
    source = identity/'big.jsonl'
    write(source, ''.join(line(i=i) for i in range(100)))
    assert source.stat().st_size > 1000
    with pytest.raises(tenant_binding.TenantBindingError):
        tenant_binding.validate_transcript(source, 'A')
    card = transcript_spool.capture(event(source), 'heartbeat')
    assert card['complete'] and card['byte_count'] == source.stat().st_size
    assert Path(card['archive_path']).read_bytes() == source.read_bytes()


def test_backlog_is_verified_in_bounded_chunks(identity, monkeypatch):
    monkeypatch.setattr(transcript_spool, 'CAPTURE_BUDGET_BYTES', 500)
    source = identity/'s.jsonl'
    write(source, ''.join(line(i=i) for i in range(50)))
    cards = drain(source)
    assert len(cards) > 3
    assert all(not card['complete'] for card in cards[:-1])
    sizes = [card['byte_count'] for card in cards]
    assert sizes == sorted(sizes) and sizes[-1] == source.stat().st_size
    archive = Path(cards[-1]['archive_path'])
    assert archive.read_bytes() == source.read_bytes()
    assert cards[-1]['sha256'] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert transcript_spool._read_queue()['A']['index_card']['sha256'] == cards[-1]['sha256']


def test_appended_lines_are_verified_before_archiving(identity):
    source = identity/'s.jsonl'
    write(source, line(i=0))
    first = transcript_spool.capture(event(source), 'heartbeat')
    write(source, line(i=1), mode='a')
    second = transcript_spool.capture(event(source), 'heartbeat')
    assert second['byte_count'] > first['byte_count']
    before = Path(second['archive_path']).read_bytes()
    write(source, line(sid='B', i=2), mode='a')
    with pytest.raises(tenant_binding.TenantBindingError):
        transcript_spool.capture(event(source), 'heartbeat')
    assert Path(second['archive_path']).read_bytes() == before
    assert transcript_spool._read_queue()['A']['index_card']['sha256'] == second['sha256']


def test_unchanged_transcript_returns_recorded_card_without_rework(identity, monkeypatch):
    source = identity/'s.jsonl'
    write(source, line())
    card = transcript_spool.capture(event(source), 'heartbeat')
    digest = Mock(side_effect=AssertionError('rehashed unchanged archive'))
    monkeypatch.setattr(transcript_spool, '_sha256', digest)
    assert transcript_spool.capture(event(source), 'heartbeat') == card


def test_rewritten_prefix_is_reverified_from_start(identity):
    source = identity/'s.jsonl'
    write(source, line(i=0) + line(i=1))
    transcript_spool.capture(event(source), 'heartbeat')
    write(source, line(i=7, pad=61) + line(i=8) + line(i=9))
    card = transcript_spool.capture(event(source), 'heartbeat')
    assert Path(card['archive_path']).read_bytes() == source.read_bytes()


def test_rewritten_prefix_with_foreign_identity_is_rejected(identity):
    source = identity/'s.jsonl'
    write(source, line(i=0) + line(i=1))
    transcript_spool.capture(event(source), 'heartbeat')
    write(source, line(sid='B', i=0) + line(i=1) + line(i=2))
    with pytest.raises(tenant_binding.TenantBindingError):
        transcript_spool.capture(event(source), 'heartbeat')


def test_bytes_past_the_verified_offset_are_discarded(identity):
    # A run that crashed after appending but before recording its progress.
    source = identity/'s.jsonl'
    write(source, line(i=0))
    card = transcript_spool.capture(event(source), 'heartbeat')
    write(Path(card['archive_path']), '{"sessionId": "B"}\n', mode='a')
    write(source, line(i=1), mode='a')
    card = transcript_spool.capture(event(source), 'heartbeat')
    assert Path(card['archive_path']).read_bytes() == source.read_bytes()


def test_line_still_being_written_waits_for_its_newline(identity):
    source = identity/'s.jsonl'
    whole = line(i=1)
    write(source, line(i=0) + whole[:20])
    card = transcript_spool.capture(event(source), 'heartbeat')
    assert Path(card['archive_path']).read_bytes() == line(i=0).encode()
    write(source, whole[20:], mode='a')
    card = transcript_spool.capture(event(source), 'heartbeat')
    assert Path(card['archive_path']).read_bytes() == source.read_bytes()


def test_overlong_line_is_rejected(identity, monkeypatch):
    monkeypatch.setattr(tenant_binding, 'MAX_LINE_BYTES', 50)
    source = identity/'s.jsonl'
    write(source, line(pad=100))
    with pytest.raises(tenant_binding.TenantBindingError):
        transcript_spool.capture(event(source), 'heartbeat')
    assert not list((identity/'archive').rglob('*.*'))


def test_concurrent_capture_of_one_session_is_skipped(identity):
    source = identity/'s.jsonl'
    write(source, line())
    lock = transcript_spool._progress_path('claude', 'A').with_suffix('.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text('held')
    assert transcript_spool.capture(event(source), 'heartbeat') is None
    stale = time.time() - transcript_spool.LOCK_STALE_SECONDS - 5
    os.utime(lock, (stale, stale))
    assert transcript_spool.capture(event(source), 'heartbeat')['complete']
    assert not lock.exists()


def test_session_keeps_its_archive_across_month_boundary(identity):
    source = identity/'s.jsonl'
    write(source, line(i=0))
    card = transcript_spool.capture(event(source), 'heartbeat')
    old = Path(card['archive_path'])
    moved = old.parent.parent/'1999-01'/old.name
    moved.parent.mkdir(parents=True)
    old.replace(moved)
    progress_path = transcript_spool._progress_path('claude', 'A')
    progress = json.loads(progress_path.read_text(encoding='utf-8'))
    progress['archive'] = str(moved)
    progress_path.write_text(json.dumps(progress), encoding='utf-8')
    write(source, line(i=1), mode='a')
    card = transcript_spool.capture(event(source), 'heartbeat')
    assert Path(card['archive_path']) == moved
    assert moved.read_bytes() == source.read_bytes()


def test_changed_credential_resets_progress_not_reuses_it(identity, monkeypatch):
    source = identity/'s.jsonl'
    write(source, line())
    transcript_spool.capture(event(source), 'heartbeat')
    progress_path = transcript_spool._progress_path('claude', 'A')
    progress = json.loads(progress_path.read_text(encoding='utf-8'))
    progress['binding'] = 'other'
    progress_path.write_text(json.dumps(progress), encoding='utf-8')
    archive_root = identity/'archive'
    start = transcript_spool._resume_offset(
        progress, source, Path(progress['archive']), 'A', 'claude', tenant_binding.current_binding())
    assert start == 0 and archive_root.exists()


# --- heartbeat throttle -----------------------------------------------------

def test_failed_heartbeat_backs_off_and_stays_reported(identity, monkeypatch):
    source = identity/'s.jsonl'
    write(source, line())
    failing = Mock(side_effect=tenant_binding.TenantBindingError('boom'))
    monkeypatch.setattr(transcript_spool, 'capture', failing)
    with pytest.raises(tenant_binding.TenantBindingError):
        transcript_monitor.heartbeat(str(source), 'A')
    # The next tool call must not redo the work, but must not read as recovery.
    with pytest.raises(transcript_monitor.CaptureBackoff, match='boom'):
        transcript_monitor.heartbeat(str(source), 'A')
    assert failing.call_count == 1
    state = json.loads(transcript_monitor.STATE_FILE.read_text(encoding='utf-8'))
    state['sessions']['A']['next_attempt'] = 0
    transcript_monitor.STATE_FILE.write_text(json.dumps(state), encoding='utf-8')
    with pytest.raises(tenant_binding.TenantBindingError):
        transcript_monitor.heartbeat(str(source), 'A')
    assert failing.call_count == 2


def test_heartbeat_throttle_is_per_session(identity, monkeypatch):
    tenant_binding.bind_session({'session_id': 'B'}, create=True)
    a, b = identity/'a.jsonl', identity/'b.jsonl'
    write(a, line('A'))
    write(b, line('B'))
    transcript_monitor.heartbeat(str(a), 'A')
    transcript_monitor.heartbeat(str(b), 'B')
    queue = transcript_spool._read_queue()
    assert set(queue) == {'A', 'B'}


def test_partial_heartbeat_resumes_soon_and_complete_waits(identity, monkeypatch):
    monkeypatch.setattr(transcript_spool, 'CAPTURE_BUDGET_BYTES', 300)
    source = identity/'s.jsonl'
    write(source, ''.join(line(i=i) for i in range(20)))
    before = time.time()
    transcript_monitor.heartbeat(str(source), 'A')
    entry = json.loads(transcript_monitor.STATE_FILE.read_text(encoding='utf-8'))['sessions']['A']
    assert entry['next_attempt'] <= before + transcript_monitor.CATCHUP_INTERVAL + 5
    assert entry.get('source_size') is None
    monkeypatch.setattr(transcript_spool, 'CAPTURE_BUDGET_BYTES', 10**9)
    entry['next_attempt'] = 0
    transcript_monitor.STATE_FILE.write_text(json.dumps({'sessions': {'A': entry}}), encoding='utf-8')
    transcript_monitor.heartbeat(str(source), 'A')
    entry = json.loads(transcript_monitor.STATE_FILE.read_text(encoding='utf-8'))['sessions']['A']
    assert entry['next_attempt'] >= before + transcript_monitor.HEARTBEAT_INTERVAL - 5
    assert entry['source_size'] == source.stat().st_size


def test_session_end_uses_larger_budget(identity, monkeypatch):
    monkeypatch.setattr(transcript_spool, 'CAPTURE_BUDGET_BYTES', 300)
    monkeypatch.setattr(transcript_monitor, 'SESSION_END_BUDGET_BYTES', 10**9)
    source = identity/'s.jsonl'
    write(source, ''.join(line(i=i) for i in range(20)))
    card = transcript_monitor.capture(str(source), 'A')
    assert card['complete'] and card['capture_event'] == 'session_end'
