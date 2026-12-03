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
At Stop, if the closing message proposes things (forward-looking build/add/change
items, not status lines), a detached background process searches Boswell once per
proposal and logs matches that (a) existed before the turn began, (b) the turn
never saw (no injected card, search result, recall or tool output carried the
address), and (c) are semantically close. Nothing is shown to the model yet: the
log is the measurement that decides whether a one-time continuation is worth
shipping (done_gate's history: an unmeasured prose trigger fired 0/23 correctly).

The hook itself only reads the transcript tail and classifies; searches run
detached so a turn never waits. Fail-open everywhere.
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
from pathlib import Path

TAIL_BYTES = 4 * 1024 * 1024
MAX_PROPOSALS = 8
SEARCH_LIMIT = 5
KEEP_PER_PROPOSAL = 4
# Provisional, for reporting only. Measured on the 2026-12-02 miss, real prior art sat at
# distance 0.45-0.55 or came only from the keyword leg (no distance), overlapping noise,
# so shadow mode logs unthresholded candidates and the firing rule is set from the log.
DESIGN_TYPES = {'plan', 'idea', 'task', 'methodology', 'decision', 'requirement'}
SEARCH_TIMEOUT = 4.0
LOG_MAX_BYTES = 2 * 1024 * 1024

HEX = re.compile(r'\b[0-9a-f]{12,64}\b')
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


def turn_context(transcript_path: str) -> dict:
    """Closing message, turn start, and every address the turn already saw."""
    rows = _tail_rows(transcript_path)
    start = None
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        attachment = row.get('attachment') or {}
        queued_human = (row.get('type') == 'attachment' and attachment.get('type') == 'queued_command'
                        and isinstance(attachment.get('prompt'), str)
                        and not attachment['prompt'].lstrip().startswith('<task-notification>')
                        and (not isinstance(attachment.get('origin'), dict)
                             or attachment['origin'].get('kind') == 'human'))
        if _is_human_claude(row) or _is_human_codex(row) or queued_human:
            start = i
            break
    if start is None:
        return {'final': '', 'started_at': '', 'seen': set()}
    seen, final = set(), ''
    for row in rows[start + 1:]:
        payload = row.get('payload') or {}
        seen |= {h[:12] for h in HEX.findall(json.dumps(row.get('attachment') or row.get('message') or payload))}
        message = row.get('message') or {}
        if row.get('type') == 'assistant':
            for block in message.get('content') or []:
                if isinstance(block, dict) and block.get('type') == 'text' and block.get('text', '').strip():
                    final = block['text']
        elif payload.get('type') == 'message' and payload.get('role') == 'assistant':
            text = ' '.join(x.get('text', '') for x in payload.get('content') or [] if isinstance(x, dict))
            if text.strip():
                final = text
    # The closing message's own hex (cited addresses) counts as seen too.
    seen |= {h[:12] for h in HEX.findall(final)}
    started = str(rows[start].get('timestamp') or '')[:19]
    return {'final': final, 'started_at': started, 'seen': seen}


def _created(result) -> str:
    return str(result.get('created_at') or '')[:19].replace(' ', 'T')


def queries(item: str) -> list[str]:
    """The whole proposal, plus its heading when it has one (keyword leg finds titles)."""
    heading = re.split(r'[.:—]\s', item, maxsplit=1)[0].strip()
    return [item] + ([heading] if heading != item and len(heading.split()) >= 3 else [])


def likely(match: dict) -> bool:
    """Provisional reporting rule; not used to block anything."""
    close = match['distance'] is not None and match['distance'] < 0.47
    titled = match['distance'] is None and match['type'] in DESIGN_TYPES
    return match['rank'] <= 3 and (close or titled)


def probe(items: list[str], seen: set, started_at: str, search) -> list[dict]:
    """Per-proposal search; keep pre-existing matches the turn never saw, unthresholded."""
    out = []
    for item in items:
        best, errors = {}, []
        for query in queries(item):
            try:
                results = search(query, limit=SEARCH_LIMIT, timeout=SEARCH_TIMEOUT).get('results') or []
            except Exception as exc:
                errors.append(type(exc).__name__)
                continue
            for rank, result in enumerate(results, 1):
                addresses = {str(result.get(k) or '')[:12] for k in ('blob_hash', 'commit_hash', 'candidate_id')} - {''}
                created = _created(result)
                if not addresses or not created or (started_at and created >= started_at) or addresses & seen:
                    continue
                distance = result.get('distance')
                card = result.get('card') if isinstance(result.get('card'), dict) else {}
                match = {'rank': rank, 'query': 'heading' if query != item else 'full',
                         'address': sorted(addresses)[0], 'created': created[:10], 'type': result.get('content_type'),
                         'distance': round(distance, 3) if isinstance(distance, (int, float)) else None,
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
    return out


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


def launch_shadow(data: dict, host: str) -> bool:
    """From a Stop hook: classify in-process, search detached. Returns True if launched."""
    try:
        if data.get('stop_hook_active') or not data.get('transcript_path'):
            return False
        context = turn_context(data['transcript_path'])
        final = data.get('last_assistant_message') or context['final']
        items = proposals(final if isinstance(final, str) else '')
        if not items:
            return False
        payload = {'host': host, 'session': hashlib.sha256(str(data.get('session_id')).encode()).hexdigest()[:16],
                   'started_at': context['started_at'], 'seen': sorted(context['seen']), 'proposals': items}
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
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'shadow', job], **kwargs)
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
    if search is None:
        import boswell_client
        search = boswell_client.search
    started = time.time()
    results = probe(payload['proposals'], set(payload.get('seen') or []), payload.get('started_at', ''), search)
    entry = {'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'host': payload.get('host'),
             'session': payload.get('session'), 'turn_started_at': payload.get('started_at'),
             'seconds': round(time.time() - started, 2), 'proposals': results,
             'would_fire': any(m.get('likely') for r in results for m in r.get('matches') or [])}
    record(entry)
    return entry


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'shadow':
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        run_job(sys.argv[2])
