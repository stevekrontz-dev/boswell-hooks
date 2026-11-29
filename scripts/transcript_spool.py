"""Incremental, idempotent Codex transcript capture with a durable outbound queue."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boswell_client
from codex_config import ARCHIVE_ROOT, PLUGIN_DATA
from session_state import safe_session_id


# v1 was shared with Claude's incompatible list queue and carried no binding.
# Leave it untouched for explicit evidence review; never assign it today's key.
QUEUE_PATH = PLUGIN_DATA / "bound_transcripts.json"
MACHINE = socket.gethostname().lower()


def _replace(src: Path, dst: Path) -> None:
    # Windows refuses to replace a file another process has open for reading
    # (hooks read these files concurrently). The window is milliseconds wide.
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.02 * (attempt + 1))


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
        _replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_queue() -> dict[str, dict]:
    try:
        value = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_queue(queue: dict[str, dict]) -> None:
    _write_json(QUEUE_PATH, queue)


# Capture is incremental. Host transcripts are append-only JSONL, and a long
# session's file grows far past any whole-file bound (867 MB was measured on
# 2026-11-28): copying and re-verifying the entire file on every heartbeat both
# failed the old 128 MB identity bound forever and cost a full-file copy on
# every attempt. Each call now verifies only complete lines appended since the
# last verified offset and appends them to the archive, CHUNK_BYTES at a time,
# recording progress after every chunk so a killed hook loses at most one chunk.
# The archive only ever holds bytes whose envelopes were checked; a source whose
# recorded path, head or tail no longer matches the archive is re-verified from 0.
#
# Work per call is proportional to the bytes appended, never to the file: the
# card's digest is a chain over chunk digests, not a re-hash of the archive.
CHUNK_BYTES = 128 * 1024 * 1024
CAPTURE_BUDGET_BYTES = CHUNK_BYTES
WINDOW_BYTES = 64 * 1024
LOCK_STALE_SECONDS = 300
DIGEST_ALGORITHM = "sha256-chain-v1"


class CaptureBusy(RuntimeError):
    """Another live process held this session's capture lock past the wait."""


def _progress_path(client: str, safe_id: str) -> Path:
    return QUEUE_PATH.parent / "capture_progress" / f"{client}-{safe_id}.json"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel32.GetLastError() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lock_is_stale(raw: str, mtime: float) -> bool:
    expired = time.time() - mtime > LOCK_STALE_SECONDS
    try:
        pid = int(raw.split()[0])
    except (IndexError, ValueError):
        # Empty or partial content is also what a lock looks like in the instant
        # between its creation and its token being written; only age breaks it.
        return expired
    return expired or not _pid_alive(pid)


def _acquire(lock: Path, wait: float = 0.0) -> str | None:
    """One capture per session at a time; parallel hooks must not interleave appends.

    A lock whose owner died (a hook killed on timeout or Ctrl+C) is broken at
    once. Breaking renames the lock aside first, so of two processes that both
    judged it stale only one claims it, and a lock re-taken in between is put back.
    """
    lock.parent.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()} {uuid.uuid4().hex}"
    deadline = time.monotonic() + wait
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                raw = lock.read_text(encoding="utf-8")
                stale = _lock_is_stale(raw, lock.stat().st_mtime)
            except FileNotFoundError:
                continue
            except OSError:
                stale = False
            if stale:
                aside = lock.with_name(f"{lock.name}.{uuid.uuid4().hex}.stale")
                try:
                    os.rename(lock, aside)
                except OSError:
                    pass
                else:
                    try:
                        if aside.read_text(encoding="utf-8") != raw:
                            os.rename(aside, lock)  # someone re-took it; restore
                        else:
                            aside.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(token)
        return token


def _release(lock: Path, token: str) -> None:
    try:
        if lock.read_text(encoding="utf-8") == token:
            lock.unlink()
    except OSError:
        pass


def _window(path: Path, start: int, end: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(start)
        return handle.read(end - start)


def _resume_offset(progress, source: Path, archive: Path, session_id: str,
                   client: str, binding: str) -> int:
    """Verified offset to continue from, or 0 when the record can't be trusted."""
    if not (isinstance(progress, dict) and progress.get("session_id") == session_id
            and progress.get("client") == client and progress.get("binding") == binding
            and progress.get("archive") == str(archive)
            and progress.get("source") == str(source)
            and progress.get("identity_seen") is True
            and isinstance(progress.get("chain"), str)):
        return 0
    verified = progress.get("verified_bytes")
    if not isinstance(verified, int) or verified <= 0:
        return 0
    try:
        if archive.stat().st_size < verified or source.stat().st_size < verified:
            return 0
        head = min(WINDOW_BYTES, verified)
        tail = max(0, verified - WINDOW_BYTES)
        if (_window(source, 0, head) != _window(archive, 0, head)
                or _window(source, tail, verified) != _window(archive, tail, verified)):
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


def capture(data: dict, event: str, budget: int | None = None, wait: float = 0.0) -> dict | None:
    """Archive newly appended transcript bytes and queue the session's card.

    Returns None when there is no transcript, no complete line yet, or (with
    wait=0) another live capture of this session holds the lock. With wait>0 a
    lock still held at the deadline raises CaptureBusy instead, so a final
    capture that could not run is reported, not mistaken for success.
    """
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
    token = _acquire(lock, wait)
    if token is None:
        if wait > 0:
            raise CaptureBusy(f"transcript capture still locked after {wait:g}s")
        return None
    try:
        return _capture_locked(data, event, source, binding, session_id, safe_id,
                               client, progress_path, budget or CAPTURE_BUDGET_BYTES)
    finally:
        _release(lock, token)


def _verify_chunk(source: Path, start: int, limit: int, session_id: str, out_path: Path):
    """Copy verified complete lines from start, up to about limit bytes.

    Returns (end, saw_identity, more, sha256_hex_of_the_copied_bytes): more is
    True when complete lines may remain beyond the chunk.
    """
    import tenant_binding
    end, seen, more = start, False, False
    digest = hashlib.sha256()
    with out_path.open("wb") as out, source.open("rb") as stream:
        stream.seek(start)
        while True:
            if end - start >= limit:
                more = bool(stream.read(1))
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
            digest.update(raw)
            end += len(raw)
    return end, seen, more, digest.hexdigest()


def _capture_locked(data, event, source, binding, session_id, safe_id, client,
                    progress_path, budget):
    import tenant_binding
    try:
        progress = json.loads(progress_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        progress = None
    archive = _archive_for(progress, session_id, client, safe_id, source.suffix or ".jsonl")
    start = _resume_offset(progress, source, archive, session_id, client, binding)
    ends = progress.get("chunk_ends") if start else None
    if start and isinstance(ends, list) and ends and ends[-1] == start:
        chain, seen = progress["chain"], True
    else:
        progress, chain, ends, seen, start = None, "", [], False, 0
    source_size = source.stat().st_size
    archive.parent.mkdir(parents=True, exist_ok=True)
    record = {"session_id": session_id, "client": client, "binding": binding,
              "archive": str(archive), "source": str(source)}

    def publish(complete):
        # Queue a card for what is archived so far. Done after every chunk, so a
        # final capture the host cancels part-way still delivers what it kept.
        card = {
            "authored_by": "Claude Code" if client == "claude" else "Codex",
            "client": client,
            "session_id": session_id,
            "machine": MACHINE,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "capture_event": event,
            "cwd": data.get("cwd"),
            "model": data.get("model"),
            "byte_count": start,
            "source_byte_count": source_size,
            "complete": complete,
            # Chain over sha256 of each chunk. The chunk boundaries needed to
            # recompute it live in the local progress record (they grow with
            # every capture); the card pins them by hash.
            "digest": {"algorithm": DIGEST_ALGORITHM, "value": chain, "chunks": len(ends),
                       "chunk_ends_sha256": hashlib.sha256(
                           json.dumps(ends, separators=(",", ":")).encode()).hexdigest()},
            "archive_path": str(archive),
            "format_note": "Raw client transcript archived without parsing; transcript schema is unstable.",
        }
        state = {**record, "verified_bytes": start, "identity_seen": True, "chain": chain,
                 "chunk_ends": list(ends), "card": card, "queued": False}
        _write_json(progress_path, state)
        _enqueue(session_id, card, binding)
        _write_json(progress_path, {**state, "queued": True})
        return card

    grew, spent, card = False, 0, None
    while True:
        descriptor, temporary = tempfile.mkstemp(dir=archive.parent, prefix='.capture-')
        os.close(descriptor)
        chunk = Path(temporary)
        try:
            end, saw, more, piece = _verify_chunk(
                source, start, min(CHUNK_BYTES, budget - spent), session_id, chunk)
            seen = seen or saw
            if end == start:
                break
            if not seen:
                # Never archive bytes before the session's identity is proven.
                raise tenant_binding.TenantBindingError(
                    'Transcript session identity could not be verified')
            if start == 0:
                _replace(chunk, archive)
            else:
                with archive.open("r+b") as dst, chunk.open("rb") as new:
                    dst.truncate(start)  # drop bytes a crashed run appended past its record
                    dst.seek(start)
                    shutil.copyfileobj(new, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
        finally:
            chunk.unlink(missing_ok=True)
        chain = hashlib.sha256(f"{chain}:{piece}".encode()).hexdigest()
        ends.append(end)
        spent += end - start
        start, grew = end, True
        done = not more
        card = publish(complete=done)
        if done or spent >= budget:
            return card
    # Reaching here means a pass read no further complete line: everything the
    # host has finished writing is archived, so the latest card is complete.
    if grew:
        return card if card.get("complete") else publish(complete=True)
    if not start:
        return None  # no complete line yet; nothing to archive
    card = progress.get("card") if isinstance(progress, dict) else None
    if isinstance(card, dict) and archive.stat().st_size == start:
        if card.get("complete") is not True:
            return publish(complete=True)
        if progress.get("queued") is not True:
            _enqueue(session_id, card, binding)
            _write_json(progress_path, {**progress, "queued": True})
        return card
    # Bytes a crashed run appended past its record, or a record with no card.
    with archive.open("r+b") as dst:
        dst.truncate(start)
    return publish(complete=True)


def _card_key(card) -> tuple:
    if not isinstance(card, dict):
        return (None, None, None)
    digest = card.get("digest")
    return (card.get("byte_count"), digest.get("value") if isinstance(digest, dict) else None,
            card.get("complete"))


class _QueueLock:
    """Serialize queue read-modify-write between capture and flush.

    Without it a flush that read the queue before a capture enqueued, then
    wrote its survivors back, silently dropped the new card while the capture's
    progress recorded it as queued. Network commits never run under this lock.
    """

    def __enter__(self):
        self.lock = QUEUE_PATH.with_name(QUEUE_PATH.name + ".lock")
        self.token = _acquire(self.lock, wait=3.0)
        if self.token is None:
            raise CaptureBusy("transcript queue still locked after 3s")
        return self

    def __exit__(self, *exc):
        _release(self.lock, self.token)
        return False


def _enqueue(session_id: str, card: dict, binding: str) -> None:
    with _QueueLock():
        queue = _read_queue()
        if _card_key(queue.get(session_id, {}).get("index_card")) != _card_key(card):
            queue[session_id] = {"index_card": card, "binding": binding}
            _write_queue(queue)


def _forget_delivered(delivered: dict[str, tuple]) -> int:
    """Remove exactly the delivered cards; keep anything enqueued meanwhile."""
    with _QueueLock():
        current = _read_queue()
        remaining = {sid: entry for sid, entry in current.items()
                     if sid not in delivered or _card_key(
                         entry.get("index_card") if isinstance(entry, dict) else None) != delivered[sid]}
        if remaining != current:
            _write_queue(remaining)
        return len(remaining)


def flush_pending_bounded(deadline_seconds: float | None = None) -> tuple[int, int]:
    """SessionEnd flush: stop starting new commits well inside the hook's timeout."""
    if deadline_seconds is None:
        deadline_seconds = FLUSH_DEADLINE_SECONDS
    return flush_pending(deadline_seconds=deadline_seconds)


FLUSH_DEADLINE_SECONDS = 25.0


def flush_pending(*, exclude_session_id: str | None = None,
                  deadline_seconds: float | None = None) -> tuple[int, int]:
    # Each delivered card is removed as soon as its commit succeeds, so a flush
    # the host cancels part-way never re-commits what it already delivered.
    queue = _read_queue()
    deadline = None if deadline_seconds is None else time.monotonic() + deadline_seconds
    done: dict[str, tuple] = {}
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
        if deadline is not None and time.monotonic() >= deadline:
            survivors[session_id] = entry  # next flush delivers it
            continue
        card = entry.get("index_card") if isinstance(entry, dict) else None
        if not isinstance(card, dict):
            _forget_delivered({session_id: _card_key(card)})  # malformed entry: drop it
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
            done[session_id] = _card_key(card)
        except boswell_client.BoswellUnavailable:
            survivors[session_id] = entry
            continue
        _forget_delivered({session_id: done[session_id]})
    if not done:
        return committed, len(survivors)
    return committed, len(_read_queue())
