import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import prior_art  # noqa: E402

H1 = 'a' * 64
H2 = 'b' * 64
OLD = 'c' * 64
UUID = '23c1b544-ccd5-49f7-b53a-1c1961d01b57'


@pytest.fixture(autouse=True)
def isolated_log(tmp_path, monkeypatch):
    log = tmp_path / 'shadow.jsonl'
    monkeypatch.setenv('BOSWELL_PRIOR_ART_LOG', str(log))
    return log


def _logged(log):
    return [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()] if log.exists() else []


def test_forward_proposals_are_kept_and_status_lines_are_not():
    text = """Here's what I'd build:
1. Add a supersedes link so corrections replace the original record
2. **Procedures that stay current**: I'd keep a runbook updated by whoever runs it
3. Built the tenant view yesterday and it passed
- What: "Still interested in tint, Stacey?" to the customer
- Deployed release 71 to Atlas at 03:40Z tonight
- ok
## Next, wire the room loop to real Claude and Codex clients
"""
    found = prior_art.proposals(text)
    assert found[0].startswith('Add a supersedes link')
    assert any('runbook' in item for item in found)
    assert any(item.startswith('Next, wire the room loop') for item in found)
    assert not any(item.startswith(('Built', 'What', 'Deployed', 'ok')) for item in found)


def test_framed_list_counts_noun_phrase_headings():
    text = ("What I'd want, ranked:\n1. **Cards that say something.** Many cards are empty.\n"
            "2. **Procedures that stay current.** I mined the transcript.\n")
    assert [p.split('.')[0] for p in prior_art.proposals(text)] == ['Cards that say something',
                                                                    'Procedures that stay current']


def test_proposal_count_is_bounded():
    text = '\n'.join(f'- Add feature number {i} to the search route' for i in range(20))
    assert len(prior_art.proposals(text)) == prior_art.MAX_PROPOSALS


def test_typed_addresses_cover_prefixes_full_hashes_and_bookmark_uuids():
    text = f'see 7a4cec1d and {H1} plus bookmark {UUID}; not a word like deadbeefcafe-ish or 1234567'
    found = prior_art.addresses_in(text)
    assert {'7a4cec1d', H1, UUID} <= found
    assert '1234567' not in found


def _claude_transcript(tmp_path, final_text='1. Add a shared agent thread for collaboration'):
    rows = [
        {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-02T10:00:00.000Z',
         'message': {'content': f'earlier turn {OLD}'}},
        {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'old answer'}]}},
        {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-02T23:00:00.000Z',
         'message': {'content': 'what is boswell missing?'}},
        {'type': 'attachment', 'attachment': {'type': 'hook_additional_context', 'hookEvent': 'UserPromptSubmit',
                                              'content': f'{{"hash":"{H1}"}}'}},
        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't',
                                                  'content': f'{{"results": [{{"blob_hash": "{H2}"}}]}}'}]}},
        {'type': 'user', 'origin': {'kind': 'task-notification'},
         'message': {'content': '<task-notification>done</task-notification>'}},
        {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': final_text}]}},
    ]
    path = tmp_path / 'claude.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    return path


def test_claude_turn_context_starts_at_the_last_human_prompt_and_labels_sources(tmp_path):
    ctx = prior_art.turn_context(str(_claude_transcript(tmp_path)))
    assert ctx['started_at'] == '2026-12-02T23:00:00' and ctx['coverage'] == 'known'
    assert ctx['final'].startswith('1. Add a shared agent thread')
    assert ctx['seen'][H1] == ['injected'] and ctx['seen'][H2] == ['search_result']
    assert OLD not in ctx['seen']  # an earlier turn's reads do not count


def test_host_supplied_closing_message_citations_count_as_seen(tmp_path):
    closing = f'1. Extend the release procedure in 7a4cec1d and bookmark {UUID} with receipts'
    ctx = prior_art.turn_context(str(_claude_transcript(tmp_path)), closing)
    assert ctx['final'] == closing
    assert ctx['seen']['7a4cec1d'] == ['citation'] and ctx['seen'][UUID] == ['citation']


def test_missing_turn_boundary_is_unknown_coverage(tmp_path):
    path = tmp_path / 'noboundary.jsonl'
    path.write_text(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '- Add x to y now'}]}}) + '\n',
                    encoding='utf-8')
    ctx = prior_art.turn_context(str(path), '- Add a new thing to the plan')
    assert ctx['coverage'] == 'unknown' and ctx['started_at'] == ''


def test_queued_human_message_starts_a_turn(tmp_path):
    rows = [
        {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-02T10:00:00Z', 'message': {'content': 'first'}},
        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': OLD}]}},
        {'type': 'attachment', 'timestamp': '2026-12-02T10:05:00Z',
         'attachment': {'type': 'queued_command', 'prompt': 'a mid-turn message', 'origin': {'kind': 'human'}}},
        {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '- Add something new to the plan'}]}},
    ]
    path = tmp_path / 'q.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    ctx = prior_art.turn_context(str(path))
    assert ctx['started_at'] == '2026-12-02T10:05:00'
    assert OLD not in ctx['seen']


def test_codex_rollout_turn_context(tmp_path):
    rows = [
        {'type': 'response_item', 'timestamp': '2026-12-02T09:00:00Z',
         'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '# AGENTS.md instructions'}]}},
        {'type': 'response_item', 'timestamp': '2026-12-02T09:01:00Z',
         'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'design the room'}]}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'developer',
                                              'content': [{'type': 'input_text', 'text': f'BOSWELL RELEVANT MEMORIES {H1}'}]}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                                              'content': [{'type': 'output_text', 'text': '- Build the room join flow for fresh sessions'}]}},
    ]
    path = tmp_path / 'rollout.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    ctx = prior_art.turn_context(str(path))
    assert ctx['started_at'] == '2026-12-02T09:01:00'
    assert ctx['seen'][H1] == ['injected']
    assert ctx['final'].startswith('- Build the room join flow')


def test_probe_drops_seen_prefixes_uuids_and_later_records():
    results = {'results': [
        {'blob_hash': H1, 'distance': 0.30, 'created_at': '2026-09-06 07:00:00+00:00', 'card': {'text': 'seen by prefix'}},
        {'candidate_id': UUID, 'blob_hash': 'e' * 64, 'distance': 0.31, 'created_at': '2026-09-06 07:00:00', 'card': {'text': 'seen bookmark'}},
        {'blob_hash': 'd' * 64, 'distance': 0.31, 'created_at': '2026-09-06 07:19:09+00:00', 'content_type': 'plan',
         'card': {'text': 'Design the tenant-neutral room discussion loop'}},
        {'blob_hash': 'f' * 64, 'distance': 0.20, 'created_at': '2026-12-02 23:30:00+00:00', 'card': {'text': 'written this turn'}},
        {'blob_hash': '1' * 64, 'distance': None, 'created_at': '2026-01-01 00:00:00+00:00', 'card': {'text': 'no distance'}},
    ]}
    seen = {H1[:8]: ['citation'], UUID: ['recall']}
    search = mock.Mock(return_value=results)
    out = prior_art.probe(['Add a shared agent thread'], seen, '2026-12-02T23:00:00', search)
    assert out['status'] == 'completed'
    matches = out['proposals'][0]['matches']
    assert [m['card'] for m in matches] == ['Design the tenant-neutral room discussion loop', 'no distance']
    assert matches[1]['distance_available'] is False


def test_probe_abstains_without_observation_only_and_on_binding_change():
    def unsupported(*_a, **_k):
        raise prior_art.ObservationUnsupported('no')
    out = prior_art.probe(['Add a thing to the plan'], {}, '', unsupported)
    assert out == {'status': 'abstained', 'reason': 'server_lacks_observation_only_search', 'proposals': []}

    class BoswellAuthRejected(Exception):
        pass

    def rebound(*_a, **_k):
        raise BoswellAuthRejected('changed')
    assert prior_art.probe(['Add a thing to the plan'], {}, '', rebound)['reason'] == 'tenant_binding_changed_or_rejected'


def test_probe_stops_at_the_total_budget():
    search = mock.Mock(return_value={'results': []})
    out = prior_art.probe(['Add one more thing to it', 'Add another thing to it'], {}, '', search, budget=0)
    assert out['status'] == 'budget_exhausted'
    search.assert_not_called()


def test_observe_search_requires_server_confirmation(monkeypatch):
    import boswell_client
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {'results': []}
    monkeypatch.setattr(boswell_client, '_request', fake_request)
    search = prior_art.observe_search('binding-1')
    with pytest.raises(prior_art.ObservationUnsupported):
        search('query', 5, 4.0)
    method, path, kwargs = calls[0]
    assert (method, path) == ('GET', '/v2/search')
    assert kwargs['params']['observe_only'] == 'true' and kwargs['expected_binding'] == 'binding-1'
    monkeypatch.setattr(boswell_client, '_request', lambda *_a, **_k: {'results': [], 'observation_only': True})
    assert search('query', 5, 4.0) == {'results': [], 'observation_only': True}


def test_launch_shadow_records_negative_turns(tmp_path, isolated_log):
    path = tmp_path / 't.jsonl'
    path.write_text(json.dumps({'type': 'user', 'origin': {'kind': 'human'}, 'message': {'content': 'hi'}}) + '\n'
                    + json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Hello.'}]}}) + '\n',
                    encoding='utf-8')
    with mock.patch.object(prior_art.subprocess, 'Popen') as popen:
        assert prior_art.launch_shadow({'session_id': 's', 'transcript_path': str(path)}, 'claude-code') is False
    popen.assert_not_called()
    assert [r['kind'] for r in _logged(isolated_log)] == ['negative']


def test_launch_shadow_runs_detached_with_the_binding_and_a_receipt(tmp_path, monkeypatch, isolated_log):
    path = _claude_transcript(tmp_path)
    monkeypatch.setattr(prior_art, '_binding', lambda: 'binding-1')
    monkeypatch.setattr(prior_art.tempfile, 'mkstemp',
                        lambda **_k: (os.open(tmp_path / 'job.json', os.O_CREAT | os.O_WRONLY), str(tmp_path / 'job.json')))
    with mock.patch.object(prior_art.subprocess, 'Popen') as popen:
        assert prior_art.launch_shadow({'session_id': 's', 'transcript_path': str(path)}, 'claude-code') is True
    args, kwargs = popen.call_args
    assert args[0][-2:] == ['shadow', str(tmp_path / 'job.json')]
    assert kwargs['stdout'] is prior_art.subprocess.DEVNULL and kwargs['stdin'] is prior_art.subprocess.DEVNULL
    if os.name == 'nt':
        assert kwargs['creationflags'] & 0x08000000  # CREATE_NO_WINDOW
    else:
        assert kwargs['start_new_session'] is True
    job = json.loads((tmp_path / 'job.json').read_text(encoding='utf-8'))
    assert job['binding'] == 'binding-1' and job['coverage'] == 'known'
    assert job['proposals'] == ['Add a shared agent thread for collaboration']
    assert job['seen'][H2] == ['search_result'] and len(job['job']) == 12
    assert [r['kind'] for r in _logged(isolated_log)] == ['launched']


def test_launch_shadow_abstains_without_a_tenant_binding(tmp_path, monkeypatch, isolated_log):
    monkeypatch.setattr(prior_art, '_binding', lambda: None)
    with mock.patch.object(prior_art.subprocess, 'Popen') as popen:
        assert prior_art.launch_shadow({'session_id': 's', 'last_assistant_message': '- Build a shared agent thread for collaboration'}, 'codex') is False
    popen.assert_not_called()
    assert _logged(isolated_log)[0]['reason'] == 'no_tenant_binding'


def test_launch_shadow_respects_stop_hook_active(tmp_path):
    with mock.patch.object(prior_art.subprocess, 'Popen') as popen:
        assert prior_art.launch_shadow({'stop_hook_active': True,
                                        'transcript_path': str(_claude_transcript(tmp_path))}, 'codex') is False
    popen.assert_not_called()


def test_run_job_logs_completion_and_removes_the_job(tmp_path, isolated_log):
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': 'codex', 'session': 'abc', 'binding': 'b', 'coverage': 'known',
                               'started_at': '2026-12-02T23:00:00', 'seen': {},
                               'proposals': ['Add a shared agent thread']}), encoding='utf-8')
    search = mock.Mock(return_value={'results': [
        {'blob_hash': 'd' * 64, 'distance': 0.3, 'created_at': '2026-09-06 07:19:09', 'content_type': 'plan',
         'card': {'text': 'room loop'}}]})
    entry = prior_art.run_job(str(job), search=search)
    assert not job.exists()
    assert entry['kind'] == 'terminal' and entry['status'] == 'completed' and entry['would_fire'] is True
    assert _logged(isolated_log)[0]['proposals'][0]['matches'][0]['card'] == 'room loop'


def test_unknown_coverage_never_counts_as_would_fire(tmp_path):
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': 'codex', 'session': 'abc', 'binding': 'b', 'coverage': 'unknown',
                               'started_at': '', 'seen': {}, 'proposals': ['Add a shared agent thread']}), encoding='utf-8')
    search = mock.Mock(return_value={'results': [
        {'blob_hash': 'd' * 64, 'distance': 0.3, 'created_at': '2026-09-06 07:19:09', 'content_type': 'plan', 'card': {'text': 'x'}}]})
    assert prior_art.run_job(str(job), search=search)['would_fire'] is False


def test_claude_stop_launches_shadow_and_still_runs_done_gate():
    import dispatcher
    with mock.patch('opening_briefing.on_stop', return_value=None), \
            mock.patch('prior_art.launch_shadow') as shadow, \
            mock.patch('done_gate.evaluate', return_value=None) as gate:
        dispatcher._stop({'session_id': 's', 'transcript_path': 'x'})
    shadow.assert_called_once()
    gate.assert_called_once()


def test_codex_stop_launches_shadow_on_turns_without_edits(monkeypatch):
    import codex_dispatcher
    monkeypatch.setattr(codex_dispatcher.opening_briefing, 'on_stop', lambda _d: None)
    monkeypatch.setattr(codex_dispatcher.session_state, 'load', lambda _sid: {})
    monkeypatch.setattr(codex_dispatcher.transcript_spool, 'capture', lambda *_a: None)
    with mock.patch('prior_art.launch_shadow') as shadow:
        assert codex_dispatcher._stop_event({'session_id': 's', 'transcript_path': 'x'}) is None
    shadow.assert_called_once_with({'session_id': 's', 'transcript_path': 'x'}, 'codex')


def test_worker_is_receipt_only_until_search_is_enabled(tmp_path, monkeypatch, isolated_log):
    monkeypatch.setattr(prior_art, 'observe_search', lambda _b: (_ for _ in ()).throw(AssertionError('no search')))
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': 'codex', 'session': 'abc', 'job': 'j1', 'binding': 'b', 'coverage': 'known',
                               'started_at': '2026-12-02T23:00:00', 'seen': {}, 'proposals': ['Add a shared agent thread']}),
                   encoding='utf-8')
    entry = prior_art.run_job(str(job))
    assert entry['status'] == 'receipt_only' and entry['would_fire'] is False and entry['job'] == 'j1'
    assert not prior_art.search_enabled()
    (isolated_log.parent / 'prior_art_search_enabled').write_text('', encoding='utf-8')
    assert prior_art.search_enabled()


def test_codex_turn_id_anchors_the_boundary_and_skips_commentary(tmp_path):
    rows = [
        {'type': 'response_item', 'timestamp': '2026-12-02T08:00:00Z',
         'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'an older prompt'}]}},
        {'type': 'event_msg', 'timestamp': '2026-12-02T09:00:00Z', 'payload': {'type': 'task_started', 'turn_id': 'turn-2'}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'commentary',
                                              'content': [{'type': 'output_text', 'text': '- Add a thing I was only musing about'}]}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                                              'content': [{'type': 'output_text', 'text': '- Build the room join flow for fresh sessions'}]}},
    ]
    path = tmp_path / 'rollout.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    ctx = prior_art.turn_context(str(path), None, 'turn-2')
    assert ctx['coverage'] == 'known' and ctx['started_at'] == '2026-12-02T09:00:00'
    assert ctx['final'] == '- Build the room join flow for fresh sessions'
    missing = prior_art.turn_context(str(path), None, 'turn-3')  # its start is not in view
    assert missing['coverage'] == 'unknown' and missing['started_at'] == ''


def test_codex_stop_without_turn_id_does_not_reuse_a_rollout_turn(tmp_path, isolated_log):
    rows = [
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
         'content': [{'type': 'input_text', 'text': 'design the room'}]}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
         'content': [{'type': 'output_text', 'text': '- Build the shared agent thread for collaboration'}]}},
    ]
    path = tmp_path / 'rollout.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    with mock.patch.object(prior_art.subprocess, 'Popen') as worker:
        assert not prior_art.launch_shadow({'transcript_path': str(path)}, 'codex')
    worker.assert_not_called()
    receipt, = _logged(isolated_log)
    assert (receipt['coverage'], receipt['kind']) == ('unknown', 'negative')


def test_delayed_codex_stop_ends_at_the_next_turn(tmp_path):
    rows = []
    for turn, address in [('first', H1), ('second', H2)]:
        rows.extend([
            {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': turn}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
             'content': [{'type': 'output_text', 'text': f'Build the room from {address}'}]}},
        ])
    path = tmp_path / 'rollout.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    ctx = prior_art.turn_context(str(path), turn_id='first')
    assert ctx['coverage'] == 'known' and ctx['final'] == f'Build the room from {H1}'
    assert H2 not in ctx['seen']


def test_an_address_keeps_every_source_it_was_seen_in(tmp_path):
    ctx = prior_art.turn_context(str(_claude_transcript(tmp_path)), f'1. Extend {H2[:8]} with receipts and more')
    assert ctx['seen'][H2] == ['search_result'] and ctx['seen'][H2[:8]] == ['citation']
    closing = f'1. Extend {H2} with receipts and more'
    assert prior_art.turn_context(str(_claude_transcript(tmp_path)), closing)['seen'][H2] == ['search_result', 'citation']


def test_launch_failure_is_recorded_and_the_job_removed(tmp_path, monkeypatch, isolated_log):
    monkeypatch.setattr(prior_art, '_binding', lambda: 'binding-1')
    job = tmp_path / 'job.json'
    monkeypatch.setattr(prior_art.tempfile, 'mkstemp', lambda **_k: (os.open(job, os.O_CREAT | os.O_WRONLY), str(job)))
    with mock.patch.object(prior_art.subprocess, 'Popen', side_effect=OSError('denied')):
        assert prior_art.launch_shadow({'session_id': 's', 'transcript_path': str(_claude_transcript(tmp_path))}, 'claude-code') is False
    assert [(r['kind'], r.get('error')) for r in _logged(isolated_log)] == [('launch_failed', 'OSError')]
    assert not job.exists()


def test_all_errors_is_failed_not_completed_and_never_fires(tmp_path):
    def broken(*_a, **_k):
        raise TimeoutError
    assert prior_art.probe(['Add one more thing to it'], {}, '', broken)['status'] == 'failed'
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': 'codex', 'session': 'a', 'job': 'j', 'binding': 'b', 'coverage': 'known',
                               'started_at': '', 'seen': {}, 'proposals': ['Add one more thing to it']}), encoding='utf-8')
    entry = prior_art.run_job(str(job), search=broken)
    assert entry['status'] == 'failed' and entry['would_fire'] is False


def test_abstained_never_fires_even_after_a_likely_match(tmp_path):
    calls = {'n': 0}

    def search(*_a, **_k):
        calls['n'] += 1
        if calls['n'] == 1:
            return {'results': [{'blob_hash': 'd' * 64, 'distance': 0.2, 'created_at': '2026-01-01 00:00:00',
                                 'content_type': 'plan', 'card': {'text': 'x'}}]}
        raise prior_art.ObservationUnsupported('no')
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': 'codex', 'session': 'a', 'job': 'j', 'binding': 'b', 'coverage': 'known',
                               'started_at': '2026-12-02T00:00:00', 'seen': {},
                               'proposals': ['Add one more thing to it', 'Add another thing to it']}), encoding='utf-8')
    entry = prior_art.run_job(str(job), search=search)
    assert entry['status'] == 'abstained' and entry['would_fire'] is False


def test_each_request_timeout_is_capped_by_the_remaining_budget():
    seen_timeouts = []

    def search(_q, limit, timeout):
        seen_timeouts.append(timeout)
        return {'results': []}
    prior_art.probe(['Add one more thing to it'], {}, '', search, budget=2.0)
    assert seen_timeouts and all(t <= 2.0 for t in seen_timeouts)
