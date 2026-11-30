"""Shared candidate event policy. Thin host shims do no independent planning."""
from __future__ import annotations

import argparse
import json
import sys

from .client import fetch_briefing, load_config, load_credential
from .contract import (
    WIRE_LIMIT,
    RoomContextError,
    identifier,
    render_context,
    require,
    strict_json,
)
from .journal import MAX_EPOCHS, Journal, session_key

QUIET_EVENTS = {"PreCompact", "Stop", "PostToolUse", "Heartbeat"}
ACTIVE_EVENTS = {"SessionStart", "PostCompact", "UserPromptSubmit", "PreToolUse", "SessionEnd"}
REFUSAL = "Boswell candidate context is not current and verified. No material action is authorized; obtain fresh turn context in the same pinned session."


def denial(name):
    output = {"continue": False, "stopReason": REFUSAL, "systemMessage": REFUSAL}
    if name == "PreToolUse":
        output["hookSpecificOutput"] = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": REFUSAL}
    return output


def dispatch(config_path, event, *, host_family, emit, fetch=fetch_briefing):
    """No event content goes to transport or disk; only explicit routing metadata is used."""
    name = None
    emission_started = False
    try:
        require(type(event) is dict, "ROOM_EVENT_INVALID")
        name = event.get("hook_event_name")
        require(type(name) is str, "ROOM_EVENT_INVALID")
        if name in QUIET_EVENTS:
            return "quiet"
        require(name in ACTIVE_EVENTS, "ROOM_EVENT_INVALID")
        if name == "PreToolUse":
            require(type(event.get("material_action", True)) is bool, "ROOM_EVENT_INVALID")
            if event.get("material_action") is False:
                return "quiet"
        key = session_key(host_family, event.get("host_id"), event.get("session_id"))
        config = load_config(config_path)
        if name == "SessionEnd":
            with Journal(config.state_root) as journal:
                journal.end_session(key)
            return "quiet"
        epoch = event.get("render_epoch")
        identifier(epoch)
        require(type(event.get("fresh_session", False)) is bool and type(event.get("fresh_render", False)) is bool,
                "ROOM_EVENT_INVALID")
        if name == "SessionStart":
            require(event.get("source") in ("startup", "resume", "compact"), "ROOM_EVENT_INVALID")
        fresh = name == "SessionStart" and event.get("fresh_session") is True and event.get("source") == "startup"
        credential = load_credential(config)
        with Journal(config.state_root) as journal:
            pin, state, new = journal.open_session(key, host_family=host_family, fingerprint=credential.fingerprint,
                room_id=config.room_id, epoch=epoch, fresh=fresh)
            new_epoch = epoch != state["render_epoch"]
            require(not new_epoch or name in ("SessionStart", "PostCompact") and event.get("fresh_render") is True
                    and epoch not in state["epochs"] and len(state["epochs"]) < MAX_EPOCHS, "ROOM_EPOCH_CHANGED")
            try:
                value = fetch(config, credential, expected_actor=pin["actor_binding"])
            except RoomContextError:
                state["needs_turn"] = True
                journal.save_state(key, state)
                raise
            state["check_count"] += 1
            if new:
                journal.bind_actor(key, value["actor_binding"])
                state["phase"] = "ready"
            if config.room_id is not None and not value["rule_context"]["room"]["active"]:
                state["phase"] = "closed"
                state["needs_turn"] = True
                journal.save_state(key, state)
                raise RoomContextError("ROOM_SESSION_INACTIVE")
            changed = value["context_hash"] != state["confirmed_context_hash"]
            needs_context = changed or state["needs_turn"] or new or new_epoch
            if name == "PreToolUse" and needs_context or name in ("SessionStart", "PostCompact") and not (new or new_epoch) and needs_context:
                state["needs_turn"] = True
                journal.save_state(key, state)
                raise RoomContextError("ROOM_CONTEXT_CHANGED")
            if not needs_context:
                journal.save_state(key, state)
                return "quiet"
            text = render_context(value)  # All required rules or nothing, never a truncated briefing.
            if new_epoch:
                state["render_epoch"] = epoch
                state["epochs"].append(epoch)
            state["phase"] = "pending"
            state["pending_context_hash"] = value["context_hash"]
            state["needs_turn"] = True
            journal.save_state(key, state)
            emission_started = True
            emit({"continue": True, "hookSpecificOutput": {"hookEventName": name, "additionalContext": text}})
            # This records a completed stdout callback/flush, NOT model receipt or obedience.
            state["phase"] = "ready"
            state["confirmed_context_hash"] = value["context_hash"]
            state["pending_context_hash"] = None
            state["needs_turn"] = False
            state["emission_count"] += 1
            journal.save_state(key, state)
            return "emitted"
    except (RoomContextError, OSError, ValueError, TypeError, KeyError):
        if emission_started:
            return "uncertain"
        emit(denial(name))
        return "blocked"


def stdout_emit(payload):
    # ASCII JSON escaping is portable across Windows console encodings; host decodes Unicode.
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n")
    sys.stdout.flush()


def main(host_family):
    parser = argparse.ArgumentParser(description="Isolated local candidate room briefing; not an installed host integration.")
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    try:
        event = strict_json(sys.stdin.buffer.read(WIRE_LIMIT + 1))
        result = dispatch(args.config, event, host_family=host_family, emit=stdout_emit)
        return 2 if result == "uncertain" else 0
    except (RoomContextError, OSError, ValueError, TypeError):
        try:
            stdout_emit(denial(None))
        except OSError:
            pass
        return 0
