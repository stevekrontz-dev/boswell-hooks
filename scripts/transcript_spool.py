"""Incremental, idempotent Codex transcript capture with a durable outbound queue."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import boswell_client
from codex_config import ARCHIVE_ROOT, PLUGIN_DATA
from session_state import safe_session_id


# v1 was shared with Claude's incompatible list queue and carried no binding.
# Leave it untouched for explicit evidence review; never assign it today's key.
QUEUE_PATH = PLUGIN_DATA / "bound_transcripts.json"
MACHINE = socket.gethostname().lower()


def _read_queue() -> dict[str, dict]:
    try:
        value = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_queue(queue: dict[str, dict]) -> None:
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(queue, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, QUEUE_PATH)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Capture is incremental. Host transcripts are append-only JSONL, and a long
# session's file grows far past any whole-file bound (867 MB was measured on
# 2026-11-28): copying and re-verifying the entire file on every heartbeat both
# failed the old 128 MB identity bound forever and cost a full-file copy on
# every attempt. Each call now verifies only complete lines appended since the
# last verified offset, at most CAPTURE_BUDGET_BYTES per call, and appends them
# to the archive. The archive only ever holds bytes whose envelopes were
# checked; a source whose already-archived prefix changed is re-verified from 0.
CAPTURE_BUDGET_BYTES = 128 * 1024 * 1024
BOUNDARY_BYTES = 64 * 1024
LOCK_STALE_SECONDS = 600


def _progress_path(client: str, safe_id: str) -> Path:
    return QUEUE_PATH.parent / "capture_progress" / f"{client}-{safe_id}.json"


def _acquire(lock: Path) -> bool:
    """One capture per session at a time; parallel tool hooks must not interleave appends."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if datetime.now().timestamp() - lock.stat().st_mtime < LOCK_STALE_SECONDS:
                    return False
                lock.unlink()
            except FileNotFoundError:
                pass
            continue
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    return False


def _read_window(path: Path, end: int) -> bytes:
    start = max(0, end - BOUNDARY_BYTES)
    with path.open("rb") as handle:
        handle.seek(start)
        return handle.read(end - start)


def _resume_offset(progress, source: Path, archive: Path, session_id: str,
                   client: str, binding: str) -> int:
    """Verified offset to continue from, or 0 when the record can't be trusted."""
    if not (isinstance(progress, dict) and progress.get("session_id") == session_id
            and progress.get("client") == client and progress.get("binding") == binding
            and progress.get("archive") == str(archive) and progress.get("identity_seen") is True):
        return 0
    verified = progress.get("verified_bytes")
    if not isinstance(verified, int) or verified <= 0:
        return 0
    try:
        if archive.stat().st_size < verified or source.stat().st_size < verified:
            return 0
        if _read_window(source, verified) != _read_window(archive, verified):
            return 0
    except OSError:
        return 0
    return verified


def _archive_for(progress, session_id: str, client: str, safe_id: str, suffix: str) -> Path:
    # Keep a session in the archive it started in, even across a month boundary.
    root = (ARCHIVE_ROOT / MACHINE).resolve()
    recorded = progress.get("archive") if isinstance(progress, dict) else None
    if (isinstance(recorded, str) and progress.get("session_id") == session_id
            and Path(recorded).name == f"{client}-{safe_id}{suffix}"):
        candidate = Path(recorded)
        try:
            if candidate.resolve().parent.parent == root:
                return candidate
        except OSError:
            pass
    return ARCHIVE_ROOT / MACHINE / datetime.now().strftime("%Y-%m") / f"{client}-{safe_id}{suffix}"


def capture(data: dict, event: str, budget: int | None = None) -> dict | None:
    """Archive newly appended transcript bytes; None if absent or already being captured."""
    transcript = data.get("transcript_path")
    if not transcript:
        return None
    source = Path(transcript)
    if not source.is_file():
        return None
    import tenant_binding
    binding = tenant_binding.bind_session(data)
    session_id = data['session_id']
    safe_id = safe_session_id(session_id)
    client = "claude" if data.get("client") == "claude" else "codex"
    progress_path = _progress_path(client, safe_id)
    lock = progress_path.with_suffix(".lock")
    if not _acquire(lock):
        return None
    try:
        return _capture_locked(data, event, source, binding, session_id, safe_id,
                               client, progress_path, budget or CAPTURE_BUDGET_BYTES)
    finally:
        lock.unlink(missing_ok=True)


def _capture_locked(data, event, source, binding, session_id, safe_id, client, progress_path, budget):
    import tenant_binding
    label = "Claude Code" if client == "claude" else "Codex"
    try:
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        progress = None
    archive = _archive_for(progress, session_id, client, safe_id, source.suffix or ".jsonl")
    start = _resume_offset(progress, source, archive, session_id, client, binding)
    source_size = source.stat().st_size
    archive.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=archive.parent, prefix='.capture-')
    chunk = Path(temporary)
    seen = start > 0
    end, complete = start, True
    try:
        with os.fdopen(descriptor, "wb") as out, source.open("rb") as stream:
            stream.seek(start)
            while True:
                if end - start >= budget:
                    complete = not stream.read(1)
                    break
                raw = stream.readline(tenant_binding.MAX_LINE_BYTES + 1)
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    if len(raw) > tenant_binding.MAX_LINE_BYTES:
                        raise tenant_binding.TenantBindingError(
                            'Transcript line exceeds bounded identity scan')
                    break  # the host is still writing this line; take it next time
                seen = tenant_binding.check_line(raw, session_id) or seen
                out.write(raw)
                end += len(raw)
        if not seen:
            raise tenant_binding.TenantBindingError('Transcript session identity could not be verified')
        previous = progress.get("card") if start and isinstance(progress, dict) else None
        if end == start and isinstance(previous, dict) and archive.stat().st_size == start:
            return previous
        if start == 0:
            os.replace(chunk, archive)
        else:
            with archive.open("r+b") as dst, chunk.open("rb") as new:
                dst.truncate(start)  # drop bytes a crashed run appended past its record
                dst.seek(start)
                shutil.copyfileobj(new, dst, 1024 * 1024)
                dst.flush()
                os.fsync(dst.fileno())
    finally:
        chunk.unlink(missing_ok=True)
    card = {
        "authored_by": label,
        "client": client,
        "session_id": session_id,
        "machine": MACHINE,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "capture_event": event,
        "cwd": data.get("cwd"),
        "model": data.get("model"),
        "byte_count": end,
        "source_byte_count": source_size,
        "complete": complete,
        "sha256": _sha256(archive),
        "archive_path": str(archive),
        "format_note": "Raw client transcript archived without parsing; transcript schema is unstable.",
    }
    tmp = progress_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"session_id": session_id, "client": client, "binding": binding,
                               "archive": str(archive), "verified_bytes": end,
                               "identity_seen": True, "card": card}), encoding="utf-8")
    os.replace(tmp, progress_path)
    queue = _read_queue()
    queued = queue.get(session_id, {}).get("index_card", {})
    if queued.get("sha256") != card["sha256"]:
        queue[session_id] = {"index_card": card, "binding": binding}
        _write_queue(queue)
    return card


def flush_pending(*, exclude_session_id: str | None = None) -> tuple[int, int]:
    queue = _read_queue()
    committed = 0
    survivors: dict[str, dict] = {}
    for session_id, entry in queue.items():
        from tenant_binding import current_binding
        binding = entry.get('binding') if isinstance(entry, dict) else None
        if not binding or binding != current_binding():
            survivors[session_id] = entry
            continue
        if session_id == exclude_session_id:
            survivors[session_id] = entry
            continue
        card = entry.get("index_card") if isinstance(entry, dict) else None
        if not isinstance(card, dict):
            continue
        try:
            client = "claude" if card.get("client") == "claude" else "codex"
            label = "Claude Code" if client == "claude" else "Codex"
            boswell_client.commit(
                branch="transcripts",
                content=card,
                content_type="transcript",
                message=(f"TRANSCRIPT: {label} {session_id[:8]} ({card.get('machine')}, "
                         f"{card.get('byte_count', '?')} bytes)"),
                tags=["transcript", f"{client}-session", str(card.get("machine", MACHINE))],
                expected_binding=binding,
            )
            committed += 1
        except boswell_client.BoswellUnavailable:
            survivors[session_id] = entry
    if queue != survivors:
        _write_queue(survivors)
    return committed, len(survivors)

