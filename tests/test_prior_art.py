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


def test_proposal_count_is_bounded():
    text = '\n'.join(f'- Add feature number {i} to the search route' for i in range(20))
    assert len(prior_art.proposals(text)) == prior_art.MAX_PROPOSALS


def _claude_transcript(tmp_path):
    rows = [
        {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-02T10:00:00.000Z',
         'message': {'content': f'earlier turn {OLD}'}},
        {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'old answer'}]}},
        {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-02T23:00:00.000Z',
         'message': {'content': 'what is boswell missing?'}},
        {'type': 'attachment', 'attachment': {'type': 'hook_additional_context', 'hookEvent': 'UserPromptSubmit',
                                              'content': f'{{"hash":"{H1}"}}'}},
        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't',
                                                  'content': f'search result {H2}'}]}},
        {'type': 'user', 'origin': {'kind': 'task-notification'},
         'message': {'content': '<task-notification>done</task-notification>'}},
        {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': '1. Add a shared agent thread for collaboration'}]}},
    ]
    path = tmp_path / 'claude.jsonl'
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    return path


def test_claude_turn_context_starts_at_the_last_human_prompt(tmp_path):
    ctx = prior_art.turn_context(str(_claude_transcript(tmp_path)))
    assert ctx['started_at'] == '2026-12-02T23:00:00'
    assert ctx['final'].startswith('1. Add a shared agent thread')
    assert H1[:12] in ctx['seen'] and H2[:12] in ctx['seen']
    assert OLD[:12] not in ctx['seen']  # an earlier turn's reads do not count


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
    assert OLD[:12] not in ctx['seen']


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
    assert H1[:12] in ctx['seen']
    assert ctx['final'].startswith('- Build the room join flow')


def test_probe_keeps_only_close_preexisting_unseen_matches():
    results = {'results': [
        {'blob_hash': H1, 'distance': 0.30, 'created_at': '2026-09-06 07:00:00+00:00', 'card': {'text': 'seen already'}},
        {'blob_hash': 'd' * 64, 'distance': 0.31, 'created_at': '2026-09-06 07:19:09+00:00', 'content_type': 'plan',
         'card': {'text': 'Design the tenant-neutral room discussion loop'}},
        {'blob_hash': 'e' * 64, 'distance': 0.50, 'created_at': '2026-09-01 00:00:00+00:00', 'card': {'text': 'loose'}},
        {'blob_hash': 'f' * 64, 'distance': 0.20, 'created_at': '2026-12-02 23:30:00+00:00', 'card': {'text': 'written this turn'}},
        {'blob_hash': '1' * 64, 'distance': None, 'created_at': '2026-01-01 00:00:00+00:00', 'card': {'text': 'keyword only'}},
    ]}
    search = mock.Mock(return_value=results)
    out = prior_art.probe(['Add a shared agent thread'], {H1[:12]}, '2026-12-02T23:00:00', search)
    # Unthresholded in shadow mode: seen and later-created records drop out, the rest are logged.
    assert [m['address'] for m in out[0]['matches']] == ['d' * 12, 'e' * 12, '1' * 12]
    assert [m['likely'] for m in out[0]['matches']] == [True, False, False]
    search.assert_called_once_with('Add a shared agent thread', limit=prior_art.SEARCH_LIMIT,
                                   timeout=prior_art.SEARCH_TIMEOUT)


def test_heading_query_finds_keyword_only_design_records_and_dedupes():
    def search(query, **_kwargs):
        if query == 'A shared workspace for two agents':
            return {'results': [{'blob_hash': 'd' * 64, 'distance': None, 'content_type': 'methodology',
                                 'created_at': '2026-09-06 09:06:56', 'card': {'text': 'A room-owned, bounded discussion loop.'}}]}
        return {'results': [{'blob_hash': 'd' * 64, 'distance': 0.6, 'content_type': 'methodology',
                             'created_at': '2026-09-06 09:06:56', 'card': {'text': 'A room-owned, bounded discussion loop.'}}]}
    item = 'A shared workspace for two agents. Codex and I coordinate through files.'
    assert prior_art.queries(item) == [item, 'A shared workspace for two agents']
    out = prior_art.probe([item], set(), '2026-12-03T00:04:21', search)
    assert len(out[0]['matches']) == 1  # one address, best rank kept
    match = out[0]['matches'][0]
    assert match['distance'] is None and match['likely'] is True  # titled design record at rank 1


def test_likely_rule_needs_a_top_rank():
    base = {'distance': 0.30, 'type': 'memory'}
    assert prior_art.likely({**base, 'rank': 3}) is True
    assert prior_art.likely({**base, 'rank': 4}) is False
    assert prior_art.likely({'rank': 1, 'distance': None, 'type': 'memory'}) is False


def test_probe_records_search_errors_without_raising():
    def broken(*_args, **_kwargs):
        raise TimeoutError
    assert prior_art.probe(['Add a thing to the plan'], set(), '', broken) == [
        {'proposal': 'Add a thing to the plan', 'matches': [], 'error': 'TimeoutError'}]


def test_framed_list_counts_noun_phrase_headings():
    text = ("What I'd want, ranked:\n1. **Cards that say something.** Many cards are empty.\n"
            "2. **Procedures that stay current.** I mined the transcript.\n")
    assert [p.split('.')[0] for p in prior_art.proposals(text)] == ['Cards that say something',
                                                                    'Procedures that stay current']


def test_launch_shadow_skips_turns_without_proposals(tmp_path):
    path = tmp_path / 't.jsonl'
    path.write_text(json.dumps({'type': 'user', 'origin': {'kind': 'human'}, 'message': {'content': 'hi'}}) + '\n'
                    + json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Hello.'}]}}) + '\n',
                    encoding='utf-8')
    with mock.patch.object(prior_art.subprocess, 'Popen') as popen:
        assert prior_art.launch_shadow({'session_id': 's', 'transcript_path': str(path)}, 'claude-code') is False
    popen.assert_not_called()


def test_launch_shadow_runs_detached_without_a_console_window(tmp_path, monkeypatch):
    path = _claude_transcript(tmp_path)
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
    assert job['proposals'] == ['Add a shared agent thread for collaboration']
    assert job['started_at'] == '2026-12-02T23:00:00'
    assert 's' not in job['session']  # hashed


def test_launch_shadow_respects_stop_hook_active(tmp_path):
    with mock.patch.object(prior_art.subprocess, 'Popen') as popen:
        assert prior_art.launch_shadow({'stop_hook_active': True,
                                        'transcript_path': str(_claude_transcript(tmp_path))}, 'codex') is False
    popen.assert_not_called()


def test_run_job_logs_and_removes_the_job(tmp_path, monkeypatch):
    log = tmp_path / 'shadow.jsonl'
    monkeypatch.setenv('BOSWELL_PRIOR_ART_LOG', str(log))
    job = tmp_path / 'job.json'
    job.write_text(json.dumps({'host': 'codex', 'session': 'abc', 'started_at': '2026-12-02T23:00:00',
                               'seen': [], 'proposals': ['Add a shared agent thread']}), encoding='utf-8')
    search = mock.Mock(return_value={'results': [
        {'blob_hash': 'd' * 64, 'distance': 0.3, 'created_at': '2026-09-06 07:19:09', 'content_type': 'plan',
         'card': {'text': 'room loop'}}]})
    entry = prior_art.run_job(str(job), search=search)
    assert not job.exists()
    assert entry['would_fire'] is True
    logged = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
    assert logged[0]['proposals'][0]['matches'][0]['card'] == 'room loop'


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
