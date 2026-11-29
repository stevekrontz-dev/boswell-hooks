"""Transcript Monitor — CC Session Auto-Capture to Boswell (boswell-hooks plugin copy).
Consensus design: CC/CW /argue 2026-03-31.

Two-tier: raw JSONL archived to ~/boswell-transcripts/{machine}/{YYYY-MM}/, rich
index card queued for Claude to commit to Boswell at next session start.

Plugin adaptations: config is imported as a SIBLING module; all state/archive
paths resolve machine-local under ~ (never inside the synced plugin dir).
In the plugin wiring, capture() runs at SessionEnd (once) and heartbeat() runs
on PostToolUse(Bash) as a 30-min mid-session safety net.
"""
import os
import sys
import json
import shutil
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from config import BOSWELL_TRANSCRIPTS_ARCHIVE, STATE_ROOT
except ImportError:
    BOSWELL_TRANSCRIPTS_ARCHIVE = Path.home() / "boswell-transcripts"
    STATE_ROOT = Path.home() / ".claude" / "hooks" / "state"

BOSWELL_BRANCH = "transcripts"
MACHINE_NAME = socket.gethostname().lower()
ARCHIVE_ROOT = BOSWELL_TRANSCRIPTS_ARCHIVE / MACHINE_NAME
# Route hook state through config.STATE_ROOT (env-overridable) instead of a
# hardcoded ~/.claude path, so the plugin is tenant/machine-portable.
STATE_FILE = STATE_ROOT / "transcript_monitor.json"
CLAUDE_PROJECTS = Path(os.environ.get(
    "CLAUDE_PROJECTS_DIR", str(Path.home() / ".claude" / "projects")))
HEARTBEAT_INTERVAL = 1800  # 30 minutes
CATCHUP_INTERVAL = 60  # an incomplete, budget-bounded capture continues soon
STATE_TTL = 7 * 86400
# SessionEnd is the last chance to archive a session that never caught up
# mid-session, so it verifies a larger backlog than a heartbeat (in 128 MB
# chunks, each recorded, so a host kill loses at most one chunk).
SESSION_END_BUDGET_BYTES = 1024 * 1024 * 1024
SESSION_END_WAIT_SECONDS = 5.0
MAX_SUMMARY_LEN = 2000
MAX_TOOL_RESULT_LEN = 50000


def get_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"last_checkpoint": 0, "last_session_id": None, "last_file_size": 0}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(f"{STATE_FILE.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        # Windows refuses the replace while another hook has the file open.
        for attempt in range(8):
            try:
                os.replace(str(tmp), str(STATE_FILE))
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def find_current_session():
    best, best_mtime = None, 0
    if not CLAUDE_PROJECTS.exists():
        return None
    for project_dir in CLAUDE_PROJECTS.iterdir():
        if not project_dir.is_dir():
            continue
        for f in project_dir.rglob("*.jsonl"):
            try:
                mtime = f.stat().st_mtime
                if mtime > best_mtime:
                    best_mtime, best = mtime, f
            except OSError:
                continue
    return best


def parse_session(jsonl_path):
    messages, session_id, first_prompt, branch, version, user_texts = [], None, None, None, None, []
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = entry.get("type")
            if etype == "user":
                msg = entry.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, str) and content:
                    if first_prompt is None:
                        first_prompt = content[:500]
                    user_texts.append(content)
                if session_id is None:
                    session_id = entry.get("sessionId")
                if branch is None:
                    branch = entry.get("gitBranch", "")
                if version is None:
                    version = entry.get("version", "")
            elif etype == "assistant":
                msg = entry.get("message", {})
                blocks = msg.get("content", [])
                if isinstance(blocks, list):
                    for block in blocks:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            text = block.get("content", "")
                            if isinstance(text, str) and len(text) > MAX_TOOL_RESULT_LEN:
                                block["content"] = text[:MAX_TOOL_RESULT_LEN] + "... [truncated]"
            messages.append(entry)
    summary_parts, char_count = [], 0
    for text in user_texts:
        remaining = MAX_SUMMARY_LEN - char_count
        if remaining <= 0:
            break
        chunk = text[:remaining]
        summary_parts.append(chunk)
        char_count += len(chunk)
    return {
        "session_id": session_id or jsonl_path.stem,
        "first_prompt": first_prompt or "",
        "summary": " | ".join(summary_parts),
        "message_count": len(messages),
        "branch": branch or "",
        "version": version or "",
        "messages": messages,
    }


def archive_session(jsonl_path, session_id):
    month_dir = ARCHIVE_ROOT / datetime.now().strftime("%Y-%m")
    month_dir.mkdir(parents=True, exist_ok=True)
    archive_path = month_dir / f"{session_id}.jsonl"
    shutil.copy2(str(jsonl_path), str(archive_path))
    return str(archive_path)


def build_index_card(parsed, archive_path):
    return {
        "session_id": parsed["session_id"],
        "machine": MACHINE_NAME,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "message_count": parsed["message_count"],
        "branch": parsed["branch"],
        "version": parsed["version"],
        "first_prompt": parsed["first_prompt"],
        "summary": parsed["summary"],
        "archive_path": archive_path,
    }


def queue_for_boswell(index_card, session_id):
    queue_file = STATE_FILE.parent / "pending_transcripts.json"
    pending = []
    if queue_file.exists():
        try:
            pending = json.loads(queue_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pending = []
    pending = [p for p in pending if p.get("session_id") != session_id]
    pending.append({
        "session_id": session_id,
        "index_card": index_card,
        "queued_at": datetime.now(timezone.utc).isoformat(),
    })
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    queue_file.write_text(json.dumps(pending, indent=2), encoding="utf-8")
    return True


def log(message):
    log_file = STATE_FILE.parent / "transcript_monitor.log"
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {message}\n")
    except OSError:
        pass


def capture(transcript_path=None, session_id=None, event='session_end', budget=None):
    # Legacy standalone entry point: explicit event identity is mandatory.
    # Raw capture avoids depending on Claude's changing message schemas.
    if not transcript_path or not session_id:
        return
    import transcript_spool
    final = event == 'session_end'
    if budget is None and final:
        budget = SESSION_END_BUDGET_BYTES
    # The final capture waits out a concurrent one and reports a lock it could
    # not get; a heartbeat simply defers to whichever hook is already capturing.
    return transcript_spool.capture({'transcript_path': transcript_path,
        'session_id': session_id, 'client': 'claude'}, event, budget=budget,
        wait=SESSION_END_WAIT_SECONDS if final else 0.0)


class CaptureBackoff(RuntimeError):
    """Raised while a failed capture waits to retry, so health stays honest."""


def _session_entries(state):
    sessions = state.get("sessions")
    return sessions if isinstance(sessions, dict) else {}


def _note(session_id, **values):
    # Per-session throttle state. One shared timestamp let any session's
    # checkpoint suppress every other session's heartbeat, and a failed capture
    # never advanced it, so the failure re-ran a full-file copy on every Bash
    # call (298 times on 2026-11-28). Values merge into the session's entry, so
    # a recorded failure survives until a capture actually succeeds. The state
    # is a throttle cache: losing a write costs one extra bounded capture.
    try:
        state = get_state()
        now = time.time()
        sessions = {sid: entry for sid, entry in _session_entries(state).items()
                    if isinstance(entry, dict) and now - float(entry.get("at", 0)) < STATE_TTL}
        entry = {**sessions.get(session_id, {}), **values, "at": now}
        sessions[session_id] = {k: v for k, v in entry.items() if v is not None}
        save_state({"sessions": sessions})
    except OSError as exc:
        log(f"heartbeat state not saved: {type(exc).__name__}")


def heartbeat(transcript_path=None, session_id=None):
    if not transcript_path or not session_id:
        return
    session_file = Path(transcript_path)
    if not session_file.is_file():
        return
    entry = _session_entries(get_state()).get(session_id) or {}
    now = time.time()
    if now < float(entry.get("next_attempt", 0)):
        if entry.get("failed"):
            # Backing off must not read as recovery in hook_health; report the
            # standing failure without redoing the work.
            raise CaptureBackoff("capture failed; retrying after backoff: " + str(entry["failed"]))
        return
    size = session_file.stat().st_size
    if size == entry.get("source_size"):
        return
    log("Heartbeat triggered")
    try:
        card = capture(str(session_file), session_id, event="heartbeat")
    except Exception as exc:
        _note(session_id, next_attempt=now + HEARTBEAT_INTERVAL,
              failed="%s: %s" % (type(exc).__name__, exc))
        raise
    if card is None:
        # Another hook holds the lock, or no complete line exists yet. Neither
        # clears a standing failure; retry soon.
        _note(session_id, next_attempt=now + CATCHUP_INTERVAL)
        if entry.get("failed"):
            raise CaptureBackoff("capture failed; retrying after backoff: " + str(entry["failed"]))
        return
    complete = card.get("complete") is not False
    # A budget-bounded partial capture resumes soon; a complete one waits.
    _note(session_id, next_attempt=now + (HEARTBEAT_INTERVAL if complete else CATCHUP_INTERVAL),
          source_size=card.get("source_byte_count") if complete else None, failed=None)


def _queue_path():
    return STATE_FILE.parent / "pending_transcripts.json"


def _read_queue():
    qf = _queue_path()
    if not qf.exists():
        return []
    try:
        data = json.loads(qf.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _write_queue(entries):
    """Crash-safe queue rewrite (temp + atomic replace)."""
    qf = _queue_path()
    qf.parent.mkdir(parents=True, exist_ok=True)
    tmp = qf.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    import os
    os.replace(str(tmp), str(qf))


def flush_pending_transcripts():
    """Commit queued transcript index-cards to Boswell IN PYTHON (no LLM).

    For each queued entry, POST to /v2/commit via boswell.commit_memory. On
    success the entry is dropped; on failure (no key, network, non-201) it is
    RETAINED so nothing is lost — the next session retries, and check_pending()
    re-emits the fallback marker so an authenticated LLM can still rescue it.

    Returns (committed_count, remaining_count). Never raises.
    """
    pending = _read_queue()
    if not pending:
        return (0, 0)
    try:
        import boswell_client
    except Exception as e:
        log(f"flush: Boswell client import failed: {e}")
        return (0, len(pending))

    survivors, committed = [], 0
    for entry in pending:
        from tenant_binding import current_binding
        binding = entry.get('binding') if isinstance(entry, dict) else None
        if not binding or binding != current_binding():
            survivors.append(entry)
            continue
        card = entry.get("index_card")
        sid = entry.get("session_id", "?")
        if not card:
            continue  # malformed entry → drop silently
        machine = card.get("machine", MACHINE_NAME)
        fp = (card.get("first_prompt") or "").replace("\n", " ")[:80]
        try:
            info = boswell_client.commit(
                branch=BOSWELL_BRANCH,
                content=card,
                content_type="transcript",
                message=f"TRANSCRIPT: {sid[:8]} ({machine}, "
                        f"{card.get('message_count', '?')} msgs) — {fp}",
                tags=["transcript", "cc-session", machine],
                expected_binding=binding,
            )
            ok = True
        except Exception as exc:
            ok, info = False, type(exc).__name__
        if ok:
            committed += 1
            commit_hash = info.get("commit_hash", "") if isinstance(info, dict) else ""
            log(f"flush: committed {sid[:8]} -> {commit_hash[:12]}")
        else:
            survivors.append(entry)
            log(f"flush: retained {sid[:8]} ({info})")
    if committed:
        _write_queue(survivors)
    return (committed, len(survivors))


def _v1_spool_count():
    """Entries the retired v1 spool left here as a dict keyed by session.

    _read_queue() treats that shape as empty, so without this count those
    unbound cards were quarantined invisibly. Count only; never read them
    for upload or rewrite the file.
    """
    try:
        data = json.loads(_queue_path().read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    return len(data) if isinstance(data, dict) else 0


def check_pending():
    """Drain the queue and return one startup notice if entries remain."""
    _committed, remaining = flush_pending_transcripts()
    remaining += _v1_spool_count()
    if remaining <= 0:
        return None
    queue_file = _queue_path()
    return (
        f"BOSWELL TRANSCRIPT QUEUE: {remaining} item(s) remain at {queue_file}. "
        "Unbound or differently bound historical entries are quarantined. "
        "Do not upload them using the currently selected credential or discard them."
    )


if __name__ == "__main__":
    cmd = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    if cmd in ("stop", "capture"):
        capture()
    elif cmd == "heartbeat":
        heartbeat()
    elif cmd == "check_pending":
        check_pending()
    elif cmd == "flush":
        c, r = flush_pending_transcripts()
        print(f"flush: committed={c} remaining={r}")
    else:
        print("Usage: transcript_monitor.py <stop|heartbeat|capture|check_pending|flush>")
        sys.exit(1)
