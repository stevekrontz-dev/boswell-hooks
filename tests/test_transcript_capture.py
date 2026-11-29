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
    assert cards[-1]['digest']['chunks'] == len(cards)
    queued = transcript_spool._read_queue()['A']['index_card']
    assert queued['digest'] == cards[-1]['digest']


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
    assert transcript_spool._read_queue()['A']['index_card']['digest'] == second['digest']


def test_unchanged_transcript_returns_recorded_card_without_rework(identity, monkeypatch):
    source = identity/'s.jsonl'
    write(source, line())
    card = transcript_spool.capture(event(source), 'heartbeat')
    archive = Path(card['archive_path'])
    before = archive.stat().st_mtime_ns
    assert transcript_spool.capture(event(source), 'heartbeat') == card
    assert archive.stat().st_mtime_ns == before


def test_digest_chains_chunk_digests_not_the_whole_archive(identity):
    source = identity/'s.jsonl'
    first = line(i=0)
    write(source, first)
    card = transcript_spool.capture(event(source), 'heartbeat')
    one = hashlib.sha256(b':' + hashlib.sha256(first.encode()).hexdigest().encode()).hexdigest()
    size1 = len(first.encode())
    assert card['digest']['value'] == one and card['digest']['chunks'] == 1
    second = line(i=1)
    write(source, second, mode='a')
    card = transcript_spool.capture(event(source), 'heartbeat')
    piece = hashlib.sha256(second.encode()).hexdigest()
    two = hashlib.sha256((one + ':' + piece).encode()).hexdigest()
    assert card['digest']['value'] == two and card['digest']['chunks'] == 2
    # The local progress record holds the boundaries; the card pins them by hash,
    # and the digest is recomputable from the archive.
    progress = json.loads(transcript_spool._progress_path('claude', 'A').read_text(encoding='utf-8'))
    ends = progress['chunk_ends']
    assert ends == [size1, size1 + len(second.encode())]
    assert card['digest']['chunk_ends_sha256'] == hashlib.sha256(
        json.dumps(ends, separators=(',', ':')).encode()).hexdigest()
    raw, prev, chain = Path(card['archive_path']).read_bytes(), 0, ''
    for end in ends:
        chain = hashlib.sha256((chain + ':' + hashlib.sha256(raw[prev:end]).hexdigest()).encode()).hexdigest()
        prev = end
    assert chain == card['digest']['value']


def test_lost_queue_update_is_repaired_without_new_bytes(identity):
    # Review finding: progress written but the queue update lost.
    source = identity/'s.jsonl'
    write(source, line())
    card = transcript_spool.capture(event(source), 'heartbeat')
    transcript_spool._write_queue({})
    progress_path = transcript_spool._progress_path('claude', 'A')
    progress = json.loads(progress_path.read_text(encoding='utf-8'))
    progress['queued'] = False
    progress_path.write_text(json.dumps(progress), encoding='utf-8')
    assert transcript_spool.capture(event(source), 'heartbeat') == card
    assert transcript_spool._read_queue()['A']['index_card'] == card
    # Once repaired it is not re-queued after a flush removes it.
    transcript_spool._write_queue({})
    transcript_spool.capture(event(source), 'heartbeat')
    assert transcript_spool._read_queue() == {}


def test_flush_keeps_cards_enqueued_while_it_was_committing(identity, monkeypatch):
    # Review finding: flush wrote back its stale survivors over a concurrent enqueue.
    source = identity/'s.jsonl'
    write(source, line(i=0))
    transcript_spool.capture(event(source), 'heartbeat')
    newer = {}
    def commit(**kwargs):
        if not newer:
            write(source, line(i=1), mode='a')
            newer.update(transcript_spool.capture(event(source), 'heartbeat'))
        return {'commit_hash': 'x'}
    monkeypatch.setattr(transcript_spool.boswell_client, 'commit', commit)
    assert transcript_spool.flush_pending() == (1, 1)
    assert transcript_spool._read_queue()['A']['index_card'] == newer


def test_each_chunk_is_recorded_so_a_kill_loses_at_most_one(identity, monkeypatch):
    monkeypatch.setattr(transcript_spool, 'CHUNK_BYTES', 400)
    source = identity/'s.jsonl'
    write(source, ''.join(line(i=i) for i in range(30)))
    real, calls = transcript_spool._verify_chunk, []
    def verify(*args):
        calls.append(args[1])
        if len(calls) == 3:
            raise KeyboardInterrupt('host killed the hook')
        return real(*args)
    monkeypatch.setattr(transcript_spool, '_verify_chunk', verify)
    with pytest.raises(KeyboardInterrupt):
        transcript_spool.capture(event(source), 'session_end', budget=10**9)
    progress = json.loads(transcript_spool._progress_path('claude', 'A').read_text(encoding='utf-8'))
    assert progress['verified_bytes'] == calls[2] > calls[1] > 0
    monkeypatch.setattr(transcript_spool, '_verify_chunk', real)
    card = transcript_spool.capture(event(source), 'session_end', budget=10**9)
    assert card['complete'] and Path(card['archive_path']).read_bytes() == source.read_bytes()


def test_resume_rejects_a_different_source_or_changed_head(identity):
    # Larger than head + tail windows, so a head change is outside the tail window.
    source = identity/'s.jsonl'
    write(source, ''.join(line(i=i, pad=200) for i in range(600)))
    assert source.stat().st_size > 2 * transcript_spool.WINDOW_BYTES
    card = transcript_spool.capture(event(source), 'heartbeat')
    progress = json.loads(transcript_spool._progress_path('claude', 'A').read_text(encoding='utf-8'))
    archive, binding = Path(card['archive_path']), tenant_binding.current_binding()
    args = (archive, 'A', 'claude', binding)
    assert transcript_spool._resume_offset(progress, source, *args) == card['byte_count']
    other = identity/'other.jsonl'
    other.write_bytes(source.read_bytes())
    assert transcript_spool._resume_offset(progress, other, *args) == 0
    raw = bytearray(source.read_bytes())
    raw[30] = ord('Z') if raw[30] != ord('Z') else ord('Y')
    source.write_bytes(bytes(raw))
    assert transcript_spool._resume_offset(progress, source, *args) == 0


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


def _lock_for(identity, owner):
    lock = transcript_spool._progress_path('claude', 'A').with_suffix('.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(f'{owner} test-token', encoding='utf-8')
    return lock


def test_live_lock_defers_a_heartbeat_and_fails_a_final_capture(identity, monkeypatch):
    source = identity/'s.jsonl'
    write(source, line())
    lock = _lock_for(identity, os.getpid())  # this process is alive
    assert transcript_spool.capture(event(source), 'heartbeat') is None
    with pytest.raises(transcript_spool.CaptureBusy):
        transcript_spool.capture(event(source), 'session_end', wait=0.2)
    monkeypatch.setattr(transcript_monitor, 'SESSION_END_WAIT_SECONDS', 0.2)
    with pytest.raises(transcript_spool.CaptureBusy):
        transcript_monitor.capture(str(source), 'A')
    assert lock.exists()


def test_lock_of_a_dead_process_is_broken_at_once(identity, monkeypatch):
    # Review finding: a hook killed mid-capture left a lock that made SessionEnd
    # skip its capture for ten minutes while health reported success.
    source = identity/'s.jsonl'
    write(source, line())
    monkeypatch.setattr(transcript_spool, '_pid_alive', lambda pid: pid != 424242)
    lock = _lock_for(identity, 424242)
    card = transcript_monitor.capture(str(source), 'A')
    assert card['complete'] and not lock.exists()


def test_old_lock_is_broken_even_if_pid_was_reused(identity):
    source = identity/'s.jsonl'
    write(source, line())
    lock = _lock_for(identity, os.getpid())
    stale = time.time() - transcript_spool.LOCK_STALE_SECONDS - 5
    os.utime(lock, (stale, stale))
    assert transcript_spool.capture(event(source), 'heartbeat')['complete']
    assert not lock.exists()


def test_pid_liveness_probe():
    import subprocess
    assert transcript_spool._pid_alive(os.getpid())
    assert not transcript_spool._pid_alive(0)
    child = subprocess.Popen([sys.executable, '-c', 'pass'])
    child.wait()
    assert not transcript_spool._pid_alive(child.pid)


def test_lock_without_a_token_yet_is_not_broken_while_young(identity):
    # Review finding: a lock read between creation and its token write looked stale.
    source = identity/'s.jsonl'
    write(source, line())
    lock = _lock_for(identity, os.getpid())
    lock.write_text('', encoding='utf-8')
    assert transcript_spool.capture(event(source), 'heartbeat') is None
    stale = time.time() - transcript_spool.LOCK_STALE_SECONDS - 5
    os.utime(lock, (stale, stale))
    assert transcript_spool.capture(event(source), 'heartbeat')['complete']


def test_cancelled_final_capture_still_queues_what_it_archived(identity, monkeypatch):
    # Review finding: chunks archived by a SessionEnd the host cancelled never
    # reached the queue, and nothing revisits an ended session.
    monkeypatch.setattr(transcript_spool, 'CHUNK_BYTES', 400)
    source = identity/'s.jsonl'
    write(source, ''.join(line(i=i) for i in range(30)))
    real, calls = transcript_spool._verify_chunk, []
    def verify(*args):
        calls.append(args[1])
        if len(calls) == 3:
            raise KeyboardInterrupt('host cancelled the hook')
        return real(*args)
    monkeypatch.setattr(transcript_spool, '_verify_chunk', verify)
    with pytest.raises(KeyboardInterrupt):
        transcript_monitor.capture(str(source), 'A')
    queued = transcript_spool._read_queue()['A']['index_card']
    assert queued['byte_count'] == calls[2] and not queued['complete']


def test_partial_line_after_a_full_chunk_still_reports_complete(identity, monkeypatch):
    # Review finding: the card stayed complete=false when only an unfinished line remained.
    first = line(i=0)
    monkeypatch.setattr(transcript_spool, 'CHUNK_BYTES', len(first.encode()))
    source = identity/'s.jsonl'
    write(source, first + '{"partial')
    card = transcript_spool.capture(event(source), 'session_end', budget=10**9)
    assert card['complete'] and card['byte_count'] == len(first.encode())
    assert transcript_spool._read_queue()['A']['index_card']['complete']


def test_card_size_does_not_grow_with_capture_count(identity):
    source = identity/'s.jsonl'
    write(source, line(i=0))
    first = transcript_spool.capture(event(source), 'heartbeat')
    for i in range(1, 40):
        write(source, line(i=i), mode='a')
        card = transcript_spool.capture(event(source), 'heartbeat')
    assert card['digest']['chunks'] == 40
    assert len(json.dumps(card['digest'])) == len(json.dumps(first['digest'])) + 1


def test_flush_removes_each_card_as_soon_as_it_is_delivered(identity, monkeypatch):
    # Review finding: a flush cancelled part-way re-committed what it had delivered.
    tenant_binding.bind_session({'session_id': 'B'}, create=True)
    for sid in ('A', 'B'):
        source = identity/f'{sid}.jsonl'
        write(source, line(sid))
        transcript_spool.capture(event(source, sid), 'heartbeat')
    delivered = []
    def commit(**kwargs):
        if delivered:
            raise KeyboardInterrupt('host cancelled the flush')
        delivered.append(kwargs['content']['session_id'])
        return {'commit_hash': 'x'}
    monkeypatch.setattr(transcript_spool.boswell_client, 'commit', commit)
    with pytest.raises(KeyboardInterrupt):
        transcript_spool.flush_pending()
    assert list(transcript_spool._read_queue()) == [s for s in ('A', 'B') if s not in delivered]


def test_bounded_flush_stops_starting_commits_at_its_deadline(identity, monkeypatch):
    tenant_binding.bind_session({'session_id': 'B'}, create=True)
    for sid in ('A', 'B'):
        source = identity/f'{sid}.jsonl'
        write(source, line(sid))
        transcript_spool.capture(event(source, sid), 'heartbeat')
    commit = Mock(return_value={'commit_hash': 'x'})
    monkeypatch.setattr(transcript_spool.boswell_client, 'commit', commit)
    assert transcript_spool.flush_pending(deadline_seconds=0) == (0, 2)
    commit.assert_not_called()
    assert transcript_spool.flush_pending(deadline_seconds=60) == (2, 0)


def test_session_end_flush_deadline_counts_from_hook_start(identity, monkeypatch):
    import dispatcher
    clock = iter([100.0, 140.0])  # hook start, then after a 40 s final capture
    monkeypatch.setattr('time.monotonic', lambda: next(clock, 140.0))
    calls = {}
    monkeypatch.setattr(transcript_monitor, 'capture', lambda *a: None)
    monkeypatch.setattr(transcript_monitor, 'flush_pending_transcripts', lambda: (0, 0))
    monkeypatch.setattr(transcript_spool, 'flush_pending_bounded',
                        lambda seconds: calls.setdefault('deadline', seconds))
    dispatcher._session_end({'transcript_path': 'x', 'session_id': 'A'})
    assert calls['deadline'] == pytest.approx(60 - 15 - 40)


def test_claude_session_end_hook_declares_a_timeout():
    hooks = json.loads((Path(__file__).parents[1]/'claude/hooks/hooks.json').read_text(encoding='utf-8'))
    timeout = hooks['hooks']['SessionEnd'][0]['hooks'][0].get('timeout')
    # Without one the host gives SessionEnd hooks a ~1.5 s budget.
    assert timeout and timeout >= 30 > transcript_monitor.SESSION_END_WAIT_SECONDS


def test_replace_retries_a_windows_sharing_violation(identity, monkeypatch):
    real, failures = os.replace, []
    def flaky(src, dst):
        if len(failures) < 3:
            failures.append(dst)
            raise PermissionError(5, 'Access is denied')
        return real(src, dst)
    monkeypatch.setattr(transcript_spool.os, 'replace', flaky)
    target = identity/'q.json'
    transcript_spool._write_json(target, {'ok': True})
    assert json.loads(target.read_text(encoding='utf-8')) == {'ok': True}
    assert len(failures) == 3
    assert not list(identity.glob('q.json.*.tmp'))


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


def test_lock_contention_does_not_clear_a_standing_failure(identity, monkeypatch):
    # Review finding: contention after a failure wiped the failure and read as healthy.
    source = identity/'s.jsonl'
    write(source, line())
    monkeypatch.setattr(transcript_spool, 'capture',
                        Mock(side_effect=tenant_binding.TenantBindingError('boom')))
    with pytest.raises(tenant_binding.TenantBindingError):
        transcript_monitor.heartbeat(str(source), 'A')
    state = json.loads(transcript_monitor.STATE_FILE.read_text(encoding='utf-8'))
    state['sessions']['A']['next_attempt'] = 0
    transcript_monitor.STATE_FILE.write_text(json.dumps(state), encoding='utf-8')
    monkeypatch.setattr(transcript_spool, 'capture', Mock(return_value=None))
    with pytest.raises(transcript_monitor.CaptureBackoff, match='boom'):
        transcript_monitor.heartbeat(str(source), 'A')
    state = json.loads(transcript_monitor.STATE_FILE.read_text(encoding='utf-8'))
    assert 'boom' in state['sessions']['A']['failed']
    monkeypatch.setattr(transcript_spool, 'capture',
                        Mock(return_value={'complete': True, 'source_byte_count': 1}))
    state['sessions']['A']['next_attempt'] = 0
    transcript_monitor.STATE_FILE.write_text(json.dumps(state), encoding='utf-8')
    transcript_monitor.heartbeat(str(source), 'A')
    state = json.loads(transcript_monitor.STATE_FILE.read_text(encoding='utf-8'))
    assert 'failed' not in state['sessions']['A']


def test_unsaved_throttle_state_does_not_fail_the_heartbeat(identity, monkeypatch):
    source = identity/'s.jsonl'
    write(source, line())
    monkeypatch.setattr(transcript_monitor, 'save_state',
                        Mock(side_effect=PermissionError(5, 'Access is denied')))
    transcript_monitor.heartbeat(str(source), 'A')
    assert transcript_spool._read_queue()['A']['index_card']['complete']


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
