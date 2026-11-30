"""Process-serialized, atomic, metadata-only candidate journal, separate from Hooks."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import time
import uuid
from pathlib import Path

from .client import read_regular
from .contract import (
    RoomContextError,
    actor_binding,
    canonical,
    digest_value,
    exact_object,
    identifier,
    require,
    strict_json,
    text_value,
)

FORMAT = 1
MAX_SESSIONS = 256
MAX_EPOCHS = 32
MAX_METADATA = 2 * 1024 * 1024
LOCK_SECONDS = 8.0
STATE_NAME = re.compile(r"[0-9a-f]{64}\.json\Z")


def session_key(host_family, host_id, session_id):
    require(host_family in ("codex", "claude"), "ROOM_EVENT_INVALID")
    text_value(host_id, 1, 4096)
    text_value(session_id, 1, 4096)
    return hashlib.sha256(canonical(["room-host-session/1", host_family, host_id, session_id])).hexdigest()


def _safe_path(path):
    require(path.is_absolute(), "ROOM_JOURNAL_INVALID")
    for ancestor in (path, *path.parents):
        require(not ancestor.is_symlink() and not getattr(ancestor, "is_junction", lambda: False)(), "ROOM_JOURNAL_INVALID")


def _pin(value):
    exact_object(value, ("fingerprint", "room_id", "actor_binding", "host_family"))
    digest_value(value["fingerprint"])
    identifier(value["room_id"], nullable=True)
    require(value["host_family"] in ("codex", "claude"), "ROOM_JOURNAL_INVALID")
    if value["actor_binding"] is not None:
        actor_binding(value["actor_binding"])


def _state(value, key):
    exact_object(value, ("format", "session_key", "render_epoch", "epochs", "phase", "confirmed_context_hash",
                         "pending_context_hash", "needs_turn", "emission_count", "check_count"))
    require(type(value["format"]) is int and value["format"] == FORMAT and value["session_key"] == key, "ROOM_JOURNAL_INVALID")
    identifier(value["render_epoch"])
    require(type(value["epochs"]) is list and 1 <= len(value["epochs"]) <= MAX_EPOCHS, "ROOM_JOURNAL_INVALID")
    for epoch in value["epochs"]:
        identifier(epoch)
    require(len(set(value["epochs"])) == len(value["epochs"]) and value["epochs"][-1] == value["render_epoch"], "ROOM_JOURNAL_INVALID")
    require(value["phase"] in ("opening", "ready", "pending", "closed", "ended"), "ROOM_JOURNAL_INVALID")
    digest_value(value["confirmed_context_hash"], nullable=True)
    digest_value(value["pending_context_hash"], nullable=True)
    require((value["phase"] == "pending") == (value["pending_context_hash"] is not None), "ROOM_JOURNAL_INVALID")
    require(type(value["needs_turn"]) is bool, "ROOM_JOURNAL_INVALID")
    for name in ("emission_count", "check_count"):
        require(type(value[name]) is int and 0 <= value[name] <= 2147483647, "ROOM_JOURNAL_INVALID")
    require((value["emission_count"] == 0) == (value["confirmed_context_hash"] is None), "ROOM_JOURNAL_INVALID")


class Journal:
    """Locks span the authority read and stdout flush; a pending write is not delivery."""

    def __init__(self, root):
        self.root = Path(root)
        self.lock = None
        self.registry = None

    def __enter__(self):
        try:
            _safe_path(self.root)
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            require(self.root.is_dir(), "ROOM_JOURNAL_INVALID")
            lock_path = self.root / ".room-context.lock"
            _safe_path(lock_path)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            self.lock = os.fdopen(fd, "r+b", buffering=0)
            require(stat.S_ISREG(os.fstat(self.lock.fileno()).st_mode), "ROOM_JOURNAL_INVALID")
            if os.fstat(self.lock.fileno()).st_size == 0:
                self.lock.write(b"\0")
            deadline = time.monotonic() + LOCK_SECONDS
            while True:
                try:
                    self.lock.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    require(time.monotonic() < deadline, "ROOM_JOURNAL_BUSY")
                    time.sleep(0.02)
            self._load_root()
            return self
        except (OSError, RoomContextError) as error:
            self.__exit__(None, None, None)
            if isinstance(error, RoomContextError):
                raise
            raise RoomContextError("ROOM_JOURNAL_UNAVAILABLE") from error

    def __exit__(self, kind, value, traceback):
        if self.lock is not None:
            self.lock.close()  # OS releases the lock, including abrupt process termination.
            self.lock = None

    def _write(self, name, value):
        raw = canonical(value)
        require(len(raw) <= MAX_METADATA, "ROOM_JOURNAL_FULL")
        target = self.root / name
        _safe_path(target)
        fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            if os.name != "nt":
                directory_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            # This is our exact newly-created temporary file, not a broad cleanup.
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _read(self, name):
        path = self.root / name
        _safe_path(path)
        return strict_json(read_regular(path, MAX_METADATA), maximum=MAX_METADATA)

    def _load_root(self):
        marker = self.root / ".room-context-root.json"
        names = {path.name for path in self.root.iterdir()}
        if not marker.exists():
            require(names == {".room-context.lock"}, "ROOM_JOURNAL_INVALID")
            root_id = str(uuid.uuid4())
            self._write(marker.name, {"format": FORMAT, "candidate": "room-briefing/1-local-candidate", "root_id": root_id})
            self._write("pins.json", {"format": FORMAT, "root_id": root_id, "pins": {}})
        marker_value = self._read(marker.name)
        exact_object(marker_value, ("format", "candidate", "root_id"))
        require(type(marker_value["format"]) is int and marker_value["format"] == FORMAT
                and marker_value["candidate"] == "room-briefing/1-local-candidate", "ROOM_JOURNAL_INVALID")
        identifier(marker_value["root_id"])
        self.registry = self._read("pins.json")
        exact_object(self.registry, ("format", "root_id", "pins"))
        require(type(self.registry["format"]) is int and self.registry["format"] == FORMAT
                and self.registry["root_id"] == marker_value["root_id"], "ROOM_JOURNAL_INVALID")
        pins = self.registry["pins"]
        require(type(pins) is dict and len(pins) <= MAX_SESSIONS, "ROOM_JOURNAL_INVALID")
        for key, pin in pins.items():
            digest_value(key)
            _pin(pin)
        for name in names:
            require(name in {".room-context.lock", marker.name, "pins.json"}
                    or STATE_NAME.fullmatch(name) is not None and name[:-5] in pins, "ROOM_JOURNAL_INVALID")

    def open_session(self, key, *, host_family, fingerprint, room_id, epoch, fresh):
        pins = self.registry["pins"]
        new = key not in pins
        if new:
            require(fresh and len(pins) < MAX_SESSIONS, "ROOM_SESSION_REQUIRED")
            pins[key] = {"host_family": host_family, "fingerprint": fingerprint, "room_id": room_id, "actor_binding": None}
            self._write("pins.json", self.registry)  # A durable pin precedes any state or output.
            state = {"format": FORMAT, "session_key": key, "render_epoch": epoch, "epochs": [epoch], "phase": "opening",
                     "confirmed_context_hash": None, "pending_context_hash": None, "needs_turn": True,
                     "emission_count": 0, "check_count": 0}
            self.save_state(key, state)
        else:
            state = self._read(key + ".json")
            _state(state, key)
        pin = pins[key]
        require(pin["host_family"] == host_family and pin["fingerprint"] == fingerprint and pin["room_id"] == room_id,
                "ROOM_BINDING_CHANGED")
        require(new or pin["actor_binding"] is not None, "ROOM_SESSION_INCOMPLETE")
        require(state["phase"] != "pending", "ROOM_EMISSION_UNCERTAIN")
        require(state["phase"] not in ("closed", "ended"), "ROOM_SESSION_INACTIVE")
        return pin, state, new

    def bind_actor(self, key, actor):
        actor_binding(actor)
        require(self.registry["pins"][key]["actor_binding"] is None, "ROOM_BINDING_CHANGED")
        self.registry["pins"][key]["actor_binding"] = actor
        self._write("pins.json", self.registry)

    def save_state(self, key, state):
        _state(state, key)
        self._write(key + ".json", state)

    def end_session(self, key):
        require(key in self.registry["pins"], "ROOM_SESSION_REQUIRED")
        state = self._read(key + ".json")
        _state(state, key)
        # Do not erase an ambiguous emission even when the host subsequently ends.
        if state["phase"] != "pending":
            state["phase"] = "ended"
            state["needs_turn"] = True
            self.save_state(key, state)
