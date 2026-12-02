"""2.4.9: a transcript beyond the bounded progress scan never stops, blocks or denies.

2.4.8 turned this size limit into a capture failure: PreCompact returned
continue:false (Codex then refused to compact) and every compact SessionStart,
PostCompact and missed-callback recovery stopped the prompt or denied the tool,
at every compaction for the rest of the session. These tests shrink MAX_SOURCE.
"""
import json
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import compaction_progress as progress
from test_compaction_progress import dispatcher, history, lab  # noqa: F401 (fixture)


def _oversize(lab, monkeypatch):
    path = Path(lab['transcript_path'])
    monkeypatch.setattr(progress, 'MAX_SOURCE', path.stat().st_size - 1)
    return path


def _session_start(lab):
    return dispatcher._session_start({**lab, 'source': 'compact'})


def test_precompact_continues_and_records_the_limit(lab, monkeypatch):
    _oversize(lab, monkeypatch)
    result = dispatcher._pre_compact(lab)
    assert result['continue'] is True
    assert 'skipped' in result['systemMessage'] and progress.SIZE_FAILURE in result['systemMessage']
    saved = progress._read(progress._paths(lab['session_id'])[0])
    assert progress.SIZE_FAILURE in saved['failure']


def test_compact_session_start_reports_once_and_never_stops(lab, monkeypatch):
    _oversize(lab, monkeypatch)
    dispatcher._pre_compact(lab)
    first = _session_start(lab)
    assert first is not None and first.get('continue') is not False
    context = first['hookSpecificOutput']['additionalContext']
    assert progress.SIZE_NOTICE in context
    second = _session_start(lab)
    assert second is None or progress.SIZE_NOTICE not in json.dumps(second)


@pytest.mark.parametrize('hook', ['UserPromptSubmit', 'PreToolUse'])
def test_missed_callback_recovery_never_blocks_or_denies(lab, monkeypatch, hook):
    path = _oversize(lab, monkeypatch)
    dispatcher._pre_compact(lab)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'type': 'compacted'}) + '\n')
    data = {**lab, 'tool_name': 'Read', 'tool_input': {}, 'prompt': 'continue'}
    assert dispatcher._recover_progress(data, hook, None) is None
    prior = {'hookSpecificOutput': {'hookEventName': hook, 'additionalContext': 'other context'}}
    assert dispatcher._recover_progress(data, hook, prior) == prior


def test_postcompact_validation_does_not_stop(lab, monkeypatch):
    _oversize(lab, monkeypatch)
    dispatcher._pre_compact(lab)
    assert dispatcher._post_compact(lab) is None


def test_markers_written_by_248_are_recognised(lab):
    path = progress._paths(lab['session_id'])[0]
    progress._write(path, {'session_id': lab['session_id'],
                           'failure': 'Transcript exceeds bounded progress scan',
                           'failed_at': time.time(), 'requested_transcript_path': lab['transcript_path']})
    result = _session_start(lab)
    assert result is not None and result.get('continue') is not False
    assert progress.SIZE_NOTICE in result['hookSpecificOutput']['additionalContext']


def test_an_oversized_single_event_is_the_same_limit(lab, monkeypatch):
    path = Path(lab['transcript_path'])
    monkeypatch.setattr(progress, 'MAX_LINE', 40)
    result = dispatcher._pre_compact(lab)
    assert result['continue'] is True and 'skipped' in result['systemMessage']
    assert progress.SIZE_NOTICE in _session_start(lab)['hookSpecificOutput']['additionalContext']
    assert path.exists()


def test_a_notice_that_cannot_fit_is_withheld_not_truncated(lab, monkeypatch):
    _oversize(lab, monkeypatch)
    dispatcher._pre_compact(lab)
    assert progress.restore(lab, max_context=len(progress.SIZE_NOTICE) - 1) is None
    assert progress.restore(lab) == progress.SIZE_NOTICE


def test_integrity_failures_still_stop(lab):
    path = progress._paths(lab['session_id'])[0]
    progress._write(path, {'session_id': lab['session_id'], 'failure': 'Transcript belongs to another session',
                           'failed_at': time.time(), 'requested_transcript_path': lab['transcript_path']})
    result = _session_start(lab)
    assert result is not None and result.get('continue') is False


def test_below_the_limit_nothing_changes(lab):
    result = dispatcher._pre_compact(lab)
    assert result == {'continue': True,
                      'systemMessage': 'Boswell evidence-backed progress checkpoint saved before compaction.'}
    context = _session_start(lab)['hookSpecificOutput']['additionalContext']
    assert context.startswith(progress.HEADER)
