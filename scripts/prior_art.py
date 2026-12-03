"""Prior-art check at the proposal moment (shadow mode): log, never block.

WHY THIS EXISTS (the owner, 2026-12-03): "we still have a problem getting you to use
boswell first before answering or building something new without checking first."
Rules saying "search first" already existed four times and did not hold. The
failure happens between forming an idea and presenting it, which no other hook
watches. Prompt-time retrieval searches the prompt's words; prior art matches the
specific ideas the agent generates afterwards. Measured on 2026-12-02: searching
the owner's question found none of the prior art the agent then duplicated, while
searching each proposal found most of it.

WHAT IT DOES
At Stop, if the closing message proposes things, a detached background process
searches Boswell once or twice per proposal and logs pre-existing records the turn
never saw. Nothing is shown to the model yet: the log is the measurement that
decides whether a one-time continuation is worth shipping (done_gate's history: an
unmeasured prose trigger fired 0/23 correctly).

MEASUREMENT HYGIENE (review 0fc9e565)
* Searches are observation-only (`observe_only=true`): ordinary search reinforces
  returned bookmarks, which would change the decay being measured. The worker
  abstains when the server does not confirm observation-only search.
* The worker carries the parent's tenant binding and every request verifies it.
* "Seen" is address-level and typed (full hashes, 8+ hex prefixes, bookmark
  UUIDs) with its source kept; a missing turn boundary is logged as unknown
  coverage rather than as an empty seen set.
* Every eligible Stop leaves a receipt (negative / launched / launch_failed) and
  the worker a terminal receipt with the same job id, so silence can't hide a
  lost worker.
* Receipt-only by default: the worker makes zero searches until the host's
  enable flag exists (set only after the API's observation-only search is
  verified on the endpoint this host uses; an old API would reinforce on the
  first request before the missing confirmation could be noticed).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

TAIL_BYTES = 4 * 1024 * 1024
MAX_PROPOSALS = 8
SEARCH_LIMIT = 5
SEARCH_TIMEOUT = 4.0
TOTAL_BUDGET_SECONDS = 20.0
KEEP_PER_PROPOSAL = 4
LOG_MAX_BYTES = 2 * 1024 * 1024
# Provisional, for reporting only. Measured on the 2026-12-02 miss, real prior art sat at
# distance 0.45-0.55 or arrived without a distance, overlapping noise, so shadow mode logs
# unthresholded candidates and the firing rule is set from the log.
DESIGN_TYPES = {'plan', 'idea', 'task', 'methodology', 'decision', 'requirement'}

UUID = re.compile(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', re.I)
HEXRUN = re.compile(r'(?<![0-9a-f-])[0-9a-f]{8,64}(?![0-9a-f-])', re.I)
LIST_ITEM = re.compile(r'^\s*(?:[-*•]|\d+[.)]|#{2,4})\s+(.+)$', re.M)
# A proposal says what to do next, not what happened.
FORWARD = re.compile(
    r"^(?:\*\*)?(?:i'd|i would|i'll|i will|we should|we could|let's|next[,:]?|propose[sd]?|recommend(?:ed)?|"
    r"add|build|create|make|write|ship|deploy|move|switch|replace|rebuild|migrate|introduce|set up|wire|"
    r"implement|extend|design|change|turn on|give|teach|split|merge|retire|track|measure)\b",
    re.I)
STATUS = re.compile(
    r"^(?:\*\*)?(?:what|when|where|why|who|status|result|done|built|added|shipped|deployed|fixed|merged|"
    r"removed|verified|passed|failed)\b\s*[:—-]?", re.I)
# A message that frames its list as proposals ("what I'd want", "what's missing")
# often uses noun-phrase headings ("Procedures that stay current."). Measured on the
# 2026-12-02 miss: verb-led matching alone found 1 of its 6 proposals.
FRAMING = re.compile(
    r"(?:what (?:i'd|i would) (?:want|build|add|do|change)|here's what i'd|(?:is|are|what's) missing|"
    r"i'd (?:build|add|propose|recommend|want)|my recommendation|proposals?\b|next steps?\b|"
    r"what (?:we|i) should (?:build|add|do))", re.I)


class ObservationUnsupported(RuntimeError):
    """The server did not confirm an observation-only search."""


def proposals(text: str) -> list[str]:
    """Forward-looking list items from a closing message."""
    found = []
    framed = bool(FRAMING.search(text or ''))
    for match in LIST_ITEM.finditer(text or ''):
        item = re.sub(r'[*_`]', '', match.group(1)).strip()
        if len(item.split()) < 4 or STATUS.match(item):
            continue
        if framed or FORWARD.match(item) or re.search(r"\b(?:I'd|I would|we should|should (?:add|build|be))\b", item, re.I):
            found.append(item[:240])
        if len(found) >= MAX_PROPOSALS:
            break
    return found


def addresses_in(value) -> set[str]:
    """Typed Boswell addresses: bookmark UUIDs, full hashes and 8+ character hex prefixes."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    found = {m.lower() for m in UUID.findall(text)}
    stripped = UUID.sub(' ', text)
    found |= {m.lower() for m in HEXRUN.findall(stripped)}
    return found


def _tail_rows(path: str):
    try:
        with open(path, 'rb') as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - TAIL_BYTES))
            data = stream.read()
    except OSError:
        return []
    lines = data.split(b'\n')
    if size > TAIL_BYTES:
        lines = lines[1:]  # first line is partial
    rows = []
    for raw in lines:
        try:
            rows.append(json.loads(raw))
        except ValueError:
            continue
    return rows


def _is_human_claude(row) -> bool:
    if row.get('type') != 'user' or row.get('isMeta') or row.get('isCompactSummary'):
        return False
    content = (row.get('message') or {}).get('content')
    if isinstance(content, list) and any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in content):
        return False
    origin = row.get('origin')
    return origin is None or (isinstance(origin, dict) and origin.get('kind') == 'human')


def _is_human_codex(row) -> bool:
    payload = row.get('payload') or {}
    if row.get('type') != 'response_item' or payload.get('type') != 'message' or payload.get('role') != 'user':
        return False
    text = ' '.join(x.get('text', '') for x in payload.get('content') or [] if isinstance(x, dict)).lstrip()
    return bool(text) and not text.startswith(('# AGENTS.md', '<environment_context', '<user_instructions',
                                               '<turn_aborted', '<task-notification>'))


def _queued_human(row) -> bool:
    attachment = row.get('attachment') or {}
    return (row.get('type') == 'attachment' and attachment.get('type') == 'queued_command'
            and isinstance(attachment.get('prompt'), str)
            and not attachment['prompt'].lstrip().startswith('<task-notification>')
            and (not isinstance(attachment.get('origin'), dict) or attachment['origin'].get('kind') == 'human'))


def _source(row) -> str:
    """Where an address in this row was seen, kept distinct for the review."""
    attachment = row.get('attachment') or {}
    payload = row.get('payload') or {}
    blob = json.dumps(row.get('message') or payload or attachment, ensure_ascii=False)
    if attachment.get('hookEvent') == 'UserPromptSubmit' or 'BOSWELL RELEVANT MEMORIES' in blob:
        return 'injected'
    if 'boswell_recall' in blob or '/v2/recall' in blob:
        return 'recall'
    # Tool output arrives JSON-in-JSON, so the key's quotes may be escaped.
    if 'boswell_search' in blob or 'boswell_semantic_search' in blob or re.search(r'\\*"results\\*"\s*:', blob):
        return 'search_result'
    return 'tool_output'


def _boundary(rows, turn_id):
    """Index of the row that starts the turn, or None when it is not in view."""
    if turn_id:
        # Codex: anchor on this turn's own start event; an older human row must
        # never stand in for a turn whose start is missing from the tail.
        for i in range(len(rows) - 1, -1, -1):
            payload = rows[i].get('payload') or {}
            if payload.get('type') == 'task_started' and payload.get('turn_id') == turn_id:
                return i
        return None
    for i in range(len(rows) - 1, -1, -1):
        if _is_human_claude(rows[i]) or _is_human_codex(rows[i]) or _queued_human(rows[i]):
            return i
    return None


def turn_context(transcript_path: str, closing: str | None = None, turn_id: str | None = None,
                 *, require_turn_id: bool = False) -> dict:
    """Closing message, turn start, coverage, and every address the turn already saw."""
    can_read_turn = bool(transcript_path) and (bool(turn_id) or not require_turn_id)
    rows = _tail_rows(transcript_path) if can_read_turn else []
    start = _boundary(rows, turn_id)
    seen: dict[str, list] = {}

    def saw(address, source):
        sources = seen.setdefault(address, [])
        if source not in sources:
            sources.append(source)
    final = ''
    if start is not None:
        for row in rows[start + 1:]:
            payload = row.get('payload') or {}
            if turn_id and row.get('type') == 'event_msg' and payload.get('type') == 'task_started':
                break
            source = _source(row)
            for address in addresses_in(row.get('attachment') or row.get('message') or payload):
                saw(address, source)
            message = row.get('message') or {}
            if row.get('type') == 'assistant':
                for block in message.get('content') or []:
                    if isinstance(block, dict) and block.get('type') == 'text' and block.get('text', '').strip():
                        final = block['text']
            elif (payload.get('type') == 'message' and payload.get('role') == 'assistant'
                  and (not turn_id or payload.get('phase') == 'final_answer')):
                # Codex commentary is not the closing message.
                text = ' '.join(x.get('text', '') for x in payload.get('content') or [] if isinstance(x, dict))
                if text.strip():
                    final = text
    used = closing if isinstance(closing, str) and closing.strip() else final
    # Addresses the closing message cites were in front of the agent; keep every source.
    for address in addresses_in(used or ''):
        saw(address, 'citation')
    return {'final': used or '', 'started_at': str(rows[start].get('timestamp') or '')[:19] if start is not None else '',
            'coverage': 'known' if start is not None else 'unknown', 'seen': seen}


def _was_seen(addresses: set[str], seen: dict) -> list | None:
    for address in addresses:
        for token, sources in seen.items():
            if len(token) >= 8 and (address.startswith(token) or token.startswith(address)):
                return sources
    return None


def _created(result) -> str:
    return str(result.get('created_at') or '')[:19].replace(' ', 'T')


def queries(item: str) -> list[str]:
    """The whole proposal, plus its heading when it has one (titles match keyword search)."""
    heading = re.split(r'[.:—]\s', item, maxsplit=1)[0].strip()
    return [item] + ([heading] if heading != item and len(heading.split()) >= 3 else [])


def likely(match: dict) -> bool:
    """Provisional reporting rule; not used to block anything."""
    close = match['distance'] is not None and match['distance'] < 0.47
    titled = match['distance'] is None and match['type'] in DESIGN_TYPES
    return match['rank'] <= 3 and (close or titled)


def observe_search(binding: str):
    """Observation-only search bound to the launching session's tenant."""
    import boswell_client

    def search(query, limit, timeout):
        response = boswell_client._request('GET', '/v2/search', params={
            'q': query[:2000], 'limit': limit, 'mode': 'hybrid', 'depth': 'surface', 'observe_only': 'true',
        }, timeout=timeout, expected_binding=binding)
        if response.get('observation_only') is not True:
            raise ObservationUnsupported('server did not confirm observation-only search')
        return response
    return search


def probe(items: list[str], seen: dict, started_at: str, search, budget: float = TOTAL_BUDGET_SECONDS) -> dict:
    """Per-proposal search; keep pre-existing records the turn never saw, unthresholded."""
    deadline = time.monotonic() + budget
    out, status, answered = [], 'completed', 0
    for item in items:
        best, errors = {}, []
        for query in queries(item):
            remaining = deadline - time.monotonic()
            if remaining < 0.5:
                status = 'budget_exhausted'
                break
            try:
                results = search(query, limit=SEARCH_LIMIT, timeout=min(SEARCH_TIMEOUT, remaining)).get('results') or []
                answered += 1
            except ObservationUnsupported:
                return {'status': 'abstained', 'reason': 'server_lacks_observation_only_search', 'proposals': out}
            except Exception as exc:
                if type(exc).__name__ == 'BoswellAuthRejected':
                    return {'status': 'abstained', 'reason': 'tenant_binding_changed_or_rejected', 'proposals': out}
                errors.append(type(exc).__name__)
                continue
            for rank, result in enumerate(results, 1):
                found = {str(result.get(k) or '').lower() for k in ('blob_hash', 'commit_hash', 'candidate_id')} - {''}
                created = _created(result)
                if not found or not created or (started_at and created >= started_at) or _was_seen(found, seen):
                    continue
                distance = result.get('distance')
                card = result.get('card') if isinstance(result.get('card'), dict) else {}
                match = {'rank': rank, 'query': 'heading' if query != item else 'full',
                         'address': sorted(found)[0][:16], 'created': created[:10], 'type': result.get('content_type'),
                         'distance': round(distance, 3) if isinstance(distance, (int, float)) else None,
                         'distance_available': isinstance(distance, (int, float)),
                         'card': str(card.get('text') or result.get('message') or '')[:200]}
                match['likely'] = likely(match)
                key = match['address']
                # Same record from both queries: keep the observation that qualifies, then the better rank.
                if key not in best or (match['likely'], -match['rank']) > (best[key]['likely'], -best[key]['rank']):
                    best[key] = match
        entry = {'proposal': item, 'matches': sorted(best.values(), key=lambda m: m['rank'])[:KEEP_PER_PROPOSAL]}
        if errors and not best:
            entry['error'] = errors[0]
        out.append(entry)
        if status == 'budget_exhausted':
            break
    if status == 'completed' and answered == 0:
        status = 'failed'  # every request errored: not a measurement
    return {'status': status, 'proposals': out}


def log_path() -> Path:
    override = os.environ.get('BOSWELL_PRIOR_ART_LOG')
    if override:
        return Path(override)
    try:
        import session_state
        root = Path(session_state.STATE_ROOT)
    except Exception:
        root = Path.home() / '.boswell' / 'hook-state'
    return root / 'prior_art_shadow.jsonl'


def record(entry: dict, path: Path | None = None) -> None:
    path = path or log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_suffix('.jsonl.1'))
    except OSError:
        pass
    with open(path, 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + '\n')


def search_enabled() -> bool:
    """Searches run only after observation-only search is verified for this host."""
    if os.environ.get('BOSWELL_PRIOR_ART_SEARCH') == '1':
        return True
    return log_path().with_name('prior_art_search_enabled').exists()


def _now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _binding() -> str | None:
    """The tenant identity this session's requests are bound to."""
    import boswell_client
    if boswell_client._BOUND_IDENTITY is not None:
        return boswell_client._BOUND_IDENTITY
    from tenant_binding import current_binding
    return current_binding()


def launch_shadow(data: dict, host: str) -> bool:
    """From a Stop hook: classify in-process, search detached. Returns True if launched."""
    try:
        if data.get('stop_hook_active'):
            return False
        session = hashlib.sha256(str(data.get('session_id')).encode()).hexdigest()[:16]
        closing = data.get('last_assistant_message')
        if not data.get('transcript_path') and not (isinstance(closing, str) and closing.strip()):
            return False
        context = turn_context(data.get('transcript_path') or '', closing, data.get('turn_id'),
                               require_turn_id=host == 'codex')
        items = proposals(context['final'])
        receipt = {'at': _now(), 'host': host, 'session': session, 'coverage': context['coverage']}
        if not items:
            record({**receipt, 'kind': 'negative'})
            return False
        binding = _binding()
        if not binding:
            record({**receipt, 'kind': 'abstained', 'reason': 'no_tenant_binding'})
            return False
        job_id = uuid.uuid4().hex[:12]
        receipt['job'] = job_id
        payload = {'host': host, 'session': session, 'job': job_id, 'binding': binding, 'coverage': context['coverage'],
                   'started_at': context['started_at'], 'seen': context['seen'], 'proposals': items}
        handle, job = tempfile.mkstemp(prefix='boswell-prior-art-', suffix='.json')
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream)
        kwargs = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL,
                  'close_fds': True, 'cwd': str(Path(__file__).resolve().parent)}
        if os.name == 'nt':
            kwargs['creationflags'] = (getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                                       | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200))
        else:
            kwargs['start_new_session'] = True
        try:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'shadow', job], **kwargs)
        except Exception as exc:
            record({**receipt, 'kind': 'launch_failed', 'error': type(exc).__name__})
            try:
                os.remove(job)
            except OSError:
                pass
            return False
        record({**receipt, 'kind': 'launched', 'proposals': len(items)})
        return True
    except Exception:
        return False


def run_job(job: str, search=None) -> dict | None:
    try:
        payload = json.loads(Path(job).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    finally:
        try:
            os.remove(job)
        except OSError:
            pass
    started = time.time()
    if search is None and not search_enabled():
        result = {'status': 'receipt_only', 'proposals': [{'proposal': p, 'matches': []} for p in payload['proposals']]}
    else:
        if search is None:
            search = observe_search(payload['binding'])
        result = probe(payload['proposals'], payload.get('seen') or {}, payload.get('started_at', ''), search)
    measured = payload.get('coverage') == 'known' and result['status'] == 'completed'
    entry = {'at': _now(), 'host': payload.get('host'), 'session': payload.get('session'), 'job': payload.get('job'),
             'kind': 'terminal', 'status': result['status'], 'reason': result.get('reason'),
             'coverage': payload.get('coverage'), 'turn_started_at': payload.get('started_at'),
             'seconds': round(time.time() - started, 2), 'proposals': result['proposals'],
             'would_fire': measured and any(m.get('likely') for r in result['proposals'] for m in r.get('matches') or [])}
    record(entry)
    return entry


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'shadow':
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        run_job(sys.argv[2])
