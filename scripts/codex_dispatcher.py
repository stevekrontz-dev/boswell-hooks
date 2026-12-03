#!/usr/bin/env python3
"""Codex-native Boswell lifecycle dispatcher.

Every handler reads one hook event from stdin and emits only documented Codex
hook JSON. Startup and retrieval fail closed by default; telemetry spools.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import boswell_client
import session_state
import transcript_spool
import work_state_orientation
import opening_briefing
from codex_config import FAIL_OPEN, HEARTBEAT_SECONDS

CORRECTIVE_RE = re.compile(
    r"\b(correct(?:ion|ed|s)?|supersed(?:e|es|ed|ing)|wrong|incorrect|mistaken|"
    r"replac(?:e|es|ed|ing)|no longer|instead of|rather than|i was wrong)\b",
    re.IGNORECASE,
)
VERIFY_RE = re.compile(
    r"(^|\s)(pytest|py\s+-m\s+pytest|python\s+-m\s+pytest|npm\s+(test|run\s+"
    r"(test|lint|build))|pnpm\s+(test|lint|build)|yarn\s+(test|lint|build)|"
    r"cargo\s+(test|check|clippy)|go\s+test|dotnet\s+test|php\s+-l|ruff\s+check|"
    r"mypy|tsc|eslint)(\s|$)",
    re.IGNORECASE,
)
FAILURE_RE = re.compile(r"exit code:\s*[1-9]|\b(failed|failure|traceback)\b", re.IGNORECASE)
READ_TOOL_RE = re.compile(r"boswell_(search|semantic_search|recall|fetch|head|log|brief|manifest)")
READ_EVIDENCE_LIMIT = 1000
READ_FACT_SCAN_CHARS = 128 * 1024
READ_FACT_JSON_CHARS = 256 * 1024
READ_FACT_SCAN_NODES = 2048
MUTATION_TOOLS = {"apply_patch", "Edit", "Write", "MultiEdit", "NotebookEdit"}
MATERIAL_TOOLS = MUTATION_TOOLS | {"Bash", "shell_command"}
APPLY_PATCH_DELETE_PREFIX = "*** Delete File: "
MAX_APPLY_PATCH_DELETE_BYTES = 8 * 1024 * 1024

# Temporary precision-first containment for prompt-time retrieval. The Atlas
# Context Assembly plan owns the durable read path; this hook only suppresses
# obvious noise until that shadow path is ready.
AUTO_CONTEXT_MAX_DISTANCE = 0.50
AUTO_CONTEXT_MAX_RESULTS = 2
# How deep a distance-less (BM25-only) row may sit and still be admitted.
AUTO_CONTEXT_LEXICAL_TOP_N = 2
AUTO_CONTEXT_CONTENT_CHARS = 600
AUTO_CONTEXT_EXCLUDED_TYPES = {
    "agent_artifact", "credential", "sacred_manifest", "skill", "task", "transcript",
}
# The manifest retains its original allowance; work has a separate 4k reserve.
ORIENTATION_MAX_CHARS = 12_000
ORIENTATION_HEADER = (
    "BOSWELL STARTUP HAS BEEN STRUCTURALLY LOADED exactly once for this session. "
    "This hook receipt satisfies the startup requirement: do not call "
    "boswell_startup again for later user messages. Use boswell_brief, search, "
    "recall, or task briefing only when the work needs them."
)


# A SessionStart that never completed used to halt the thread for its whole
# life: the host killed the hook at its timeout during a machine-wide I/O stall
# (or Boswell was briefly unreachable), no cache was written, and every later
# prompt and material tool then failed closed with nothing ever retrying.
# Recovery performs the single startup that SessionStart owed, bounded so it
# fits inside the smaller PreToolUse budget, and backs off so a real outage
# does not turn every event into a network wait. An explicit startup_loaded of
# False is a safety verdict (over-budget orientation) and is never retried.
STARTUP_RECOVERY_BACKOFF_SECONDS = 20.0
PRE_TOOL_RECOVERY_TIMEOUT = 6.0
RECOVERY_NOTICE = (
    "Boswell continuity recovered: SessionStart had not completed for this "
    "session, so the startup receipt is injected now."
)


class OrientationBudgetExceeded(RuntimeError):
    pass


def _input() -> dict:
    try:
        value = json.loads(sys.stdin.read() or "{}")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _emit(value: dict | None) -> None:
    if value:
        # Hook subprocess stdout can inherit a legacy Windows code page even
        # though Codex expects JSON. ASCII escapes preserve the exact Unicode
        # payload while avoiding UnicodeEncodeError before Codex can parse it.
        sys.stdout.write(json.dumps(value, ensure_ascii=True))


def _context(event: str, text: str, *, system_message: str | None = None) -> dict:
    result = {
        "continue": True,
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": text},
    }
    if system_message:
        result["systemMessage"] = system_message
    return result


def _stop(reason: str) -> dict:
    if FAIL_OPEN:
        return {"continue": True, "systemMessage": f"Boswell warning (fail-open override): {reason}"}
    return {"continue": False, "stopReason": reason, "systemMessage": reason}


def _deny(reason: str) -> dict:
    if FAIL_OPEN:
        return {"systemMessage": f"Boswell warning (fail-open override): {reason}"}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _clip(value: object, limit: int) -> object:
    if not isinstance(value, str) or len(value) <= limit:
        return value
    return value[:max(0, limit - 1)].rstrip() + "…"


def _legacy_task(task: object, *, assigned: bool = False) -> dict | None:
    if not isinstance(task, dict):
        return None
    # Old startup payloads mixed claimed/blocked work into `open_tasks` and
    # omitted status. Never offer ambiguous rows as available work. Explicitly
    # assigned `my_tasks` remain useful even on the legacy contract.
    if not assigned and task.get("status") != "open":
        return None
    projected = {
        "id": task.get("id"),
        "title": _clip(task.get("title") or task.get("description") or "", 140),
        "branch": task.get("branch"),
        "priority": task.get("priority"),
        "assigned_to": task.get("assigned_to"),
        "status": task.get("status") or ("assigned" if assigned else "open"),
    }
    if assigned and task.get("description"):
        projected["description"] = _clip(task["description"], 280)
    return {key: value for key, value in projected.items() if value is not None}


def _orientation(payload: dict, *, max_chars: int = ORIENTATION_MAX_CHARS) -> str:
    import memory_cards
    try:
        card_context=memory_cards.orient(payload,ORIENTATION_HEADER,max_chars)
    except ValueError as exc:
        raise OrientationBudgetExceeded(str(exc)) from exc
    if card_context is not None:
        return card_context
    continuity = payload.get("continuity")
    if isinstance(continuity, dict):
        projection = {
            key: payload.get(key) for key in (
                "local_time", "sacred_manifest", "continuity", "retrieval",
                "retrieval_priming", "agent_id", "context_used",
                "quarantine_alert", "hygiene_alert", "startup_integrity",
            ) if payload.get(key) is not None
        }
    else:
        recent = []
        for item in (payload.get("recent_thread") or [])[:3]:
            if not isinstance(item, dict):
                continue
            recent.append({
                key: value for key, value in {
                    "commit_hash": item.get("commit_hash"),
                    "branch": item.get("branch"),
                    "message": _clip(item.get("message") or "", 180),
                    "created_at": item.get("created_at"),
                    "age": item.get("age"),
                }.items() if value is not None
            })
        assigned_tasks = [
            projected for projected in (
                _legacy_task(item, assigned=True)
                for item in (payload.get("my_tasks") or [])[:3]
            ) if projected
        ]
        open_tasks = [
            projected for projected in (
                _legacy_task(item) for item in (payload.get("open_tasks") or [])[:6]
            ) if projected
        ]
        behavioral_context = []
        for item in (payload.get("behavioral_context") or [])[:3]:
            if not isinstance(item, dict):
                continue
            behavioral_context.append({
                key: value for key, value in {
                    "commit_hash": item.get("commit_hash"),
                    "message": _clip(item.get("message") or "", 220),
                    "episode_id": item.get("episode_id"),
                    "created_at": item.get("created_at"),
                }.items() if value is not None
            })
        projection = {
            "local_time": payload.get("local_time"),
            "sacred_manifest": payload.get("sacred_manifest"),
            "recent_thread": recent,
            "my_tasks": assigned_tasks,
            "open_tasks": open_tasks,
            "expiring_bookmarks": (payload.get("expiring_bookmarks") or [])[:2],
            "behavioral_context": behavioral_context,
            "startup_integrity": {
                "contract": "legacy-startup-projection-v1",
                "status": "degraded",
                "degraded_components": [{
                    "component": "server_contract",
                    "reason": "legacy_payload",
                }],
            },
        }
        projection = {
            key: value for key, value in projection.items()
            if value not in (None, [], {})
        }

    projection["work_state"] = work_state_orientation.project(payload.get("work_state"))
    if isinstance(payload.get("work_briefing"), dict):
        projection["work_briefing"] = payload["work_briefing"]

    # Detach nested references before the budget reducer mutates its projection;
    # the full raw response remains intact in the durable session cache.
    projection = json.loads(json.dumps(projection, ensure_ascii=False, default=str))
    integrity = projection.get("startup_integrity")
    if not isinstance(integrity, dict):
        integrity = {
            "contract": "hook-projection-v1",
            "status": "degraded",
            "degraded_components": [{
                "component": "server_integrity",
                "reason": "missing",
            }],
        }
        projection["startup_integrity"] = integrity
    integrity["hook_projection"] = {
        "status": "within_limit",
        "max_chars": max_chars,
    }
    work = projection["work_state"]
    hook_trimmed = work["projection"]["hook_projection"]["status"] == "trimmed"
    if work["projection"]["status"] != "ok":
        if integrity.get("status") == "ok":
            integrity["status"] = "degraded"
        degraded = integrity.setdefault("degraded_components", [])
        if isinstance(degraded, list) and not any(
            isinstance(item, dict) and item.get("component") == "work_state" for item in degraded
        ):
            degraded.append({"component": "work_state", "reason": work["projection"]["status"]})

    def render() -> str:
        work_state_orientation.refresh(work)
        return ORIENTATION_HEADER + "\n" + json.dumps(
            projection, ensure_ascii=False, separators=(",", ":"))

    if len(render()) <= max_chars:
        integrity["hook_projection"]["status"] = "trimmed" if hook_trimmed else "within_limit"
        return render()

    continuity = projection.get("continuity") or {}
    narrative = continuity.get("narrative_thread") or {}
    decisions = continuity.get("key_decisions_and_tensions") or {}
    reducible = [
        (continuity.get("decay_blind_spots"), 0),
        (decisions.get("recent_decisions"), 1),
        (narrative.get("recent"), 1),
        (projection.get("retrieval_priming"), 1),
        (decisions.get("blocked_work"), 1),
        (decisions.get("active_work"), 1),
        (projection.get("expiring_bookmarks"), 0),
        (projection.get("open_tasks"), 0),
        (projection.get("behavioral_context"), 1),
        (projection.get("recent_thread"), 1),
        (projection.get("my_tasks"), 1),
        (work["unfinished_tasks"], 0),
        (work["projection"]["errors"], 0),
    ]
    for items, minimum in reducible:
        while isinstance(items, list) and len(items) > minimum and len(render()) > max_chars:
            items.pop()
            hook_trimmed = True

    if len(render()) > max_chars:
        for key in ("retrieval_priming", "retrieval", "expiring_bookmarks",
                    "open_tasks", "behavioral_context", "recent_thread"):
            if projection.pop(key, None) is not None:
                hook_trimmed = True

    if len(render()) > max_chars:
        compact = {
            key: projection.get(key) for key in (
                "local_time", "sacred_manifest", "agent_id", "startup_integrity", "work_state", "work_briefing")
            if projection.get(key) is not None
        }
        if continuity:
            compact["continuity"] = {
                "narrative_thread": {"status": "omitted_for_hook_budget"},
                "emotional_trajectory": continuity.get("emotional_trajectory"),
                "key_decisions_and_tensions": {
                    "center_of_gravity": decisions.get("center_of_gravity", []),
                    "active_work": (decisions.get("active_work") or [])[:1],
                    "tension_coverage": decisions.get("tension_coverage"),
                },
            }
        projection = compact
        hook_trimmed = True
    briefing = projection.get("work_briefing")
    if isinstance(briefing, dict):
        tasks = briefing.get("tasks")
        while isinstance(tasks, list) and tasks and len(render()) > max_chars:
            tasks.pop()
            briefing["returned"] = len(tasks)
            total = briefing.get("unfinished_count")
            briefing["omitted_count"] = max(0, total - len(tasks)) if type(total) is int else None
            briefing["truncated"] = True
            hook_trimmed = True
    integrity["hook_projection"]["status"] = (
        "trimmed" if hook_trimmed else "within_limit")
    rendered = render()
    if len(rendered) > max_chars:
        raise OrientationBudgetExceeded(
            f"Boswell orientation is {len(rendered)} characters; "
            f"hard limit is {max_chars}"
        )
    return rendered


def _session_start(data: dict, *, max_chars: int = ORIENTATION_MAX_CHARS) -> dict:
    fresh_startup = False
    sid = data.get("session_id")
    state = session_state.load(sid)
    cached = session_state.load_startup_cache(sid)
    source = data.get("source")
    if source == "compact":
        if cached is None:
            return _stop("Boswell orientation cache is missing after compaction.")
        return _restore_progress(data, "SessionStart")
    # Codex can deliver more than one thread-start hook when a long session is
    # resumed.  The original SessionStart context is already in the transcript,
    # so replaying it on every cached startup/resume only duplicates developer
    # context and can make the transcript grow explosively.  A clear event is
    # different: it creates a fresh model context and therefore still needs the
    # cached orientation below.
    if source in {"startup", "resume"} and state.get("startup_loaded") and cached is not None:
        return None
    if not state.get("startup_loaded") or cached is None:
        try:
            cached = boswell_client.startup()
        except boswell_client.BoswellUnavailable as exc:
            return _stop(f"Boswell startup failed; substantive work is halted: {exc}")
        session_state.save_startup_cache(sid, cached)
        fresh_startup = True
        state["startup_loaded"] = True
        state["startup_loaded_at"] = time.time()
        state["startup_calls"] = int(state.get("startup_calls", 0)) + 1
        state["mutations"] = []
        state["verifications"] = []
        state["closed_mutation_seq"] = 0
        session_state.save(sid, state)
    try:
        transcript_spool.flush_pending(exclude_session_id=str(sid) if sid else None)
    except Exception:
        pass
    try:
        orientation = _orientation(cached, max_chars=max_chars)
    except OrientationBudgetExceeded as exc:
        state["startup_loaded"] = False
        session_state.save(sid, state)
        return _stop(f"Boswell startup orientation exceeded its safety budget: {exc}")
    if fresh_startup:
        import installation_health
        installation_health.note('startup', data)
    return _context("SessionStart", orientation)


def _recover_startup(sid: str | None, state: dict, *,
                     timeout: float | None = None) -> tuple[dict | None, str | None]:
    """Perform the one startup SessionStart owed but never delivered.

    Returns (payload, None) on success after the durable cache and mutable
    state are written, or (None, reason) when Boswell refused, was unreachable,
    or the last attempt was too recent.
    """
    now = time.time()
    last_attempt = float(state.get("startup_recovery_at", 0))
    if now - last_attempt < STARTUP_RECOVERY_BACKOFF_SECONDS:
        return None, (
            "startup recovery already attempted "
            f"{int(now - last_attempt)}s ago; retrying shortly"
        )
    state["startup_recovery_at"] = now
    state["startup_recovery_attempts"] = int(state.get("startup_recovery_attempts", 0)) + 1
    try:
        payload = boswell_client.startup(timeout=timeout)
    except boswell_client.BoswellUnavailable as exc:
        session_state.save(sid, state)
        return None, str(exc)
    session_state.save_startup_cache(sid, payload)
    state["startup_loaded"] = True
    state["startup_loaded_at"] = now
    state["startup_calls"] = int(state.get("startup_calls", 0)) + 1
    state["startup_recovered"] = True
    state.setdefault("mutations", [])
    state.setdefault("verifications", [])
    state.setdefault("closed_mutation_seq", 0)
    session_state.save(sid, state)
    return payload, None


def _recovered_context(event: str, sid: str | None, state: dict, cached: dict, *,
                       max_chars: int = ORIENTATION_MAX_CHARS) -> dict:
    try:
        orientation = _orientation(cached, max_chars=max_chars)
    except OrientationBudgetExceeded as exc:
        state["startup_loaded"] = False
        session_state.save(sid, state)
        return _stop(f"Boswell startup orientation exceeded its safety budget: {exc}")
    return _context(event, orientation, system_message=RECOVERY_NOTICE)


def prompt_startup_gate(data: dict, *, max_chars: int = ORIENTATION_MAX_CHARS) -> dict | None:
    """Shared prompt-time continuity gate for the Codex and Claude adapters.

    Returns None when the session already holds its durable startup receipt.
    Otherwise it recovers the missing startup and returns the receipt as
    prompt context, or a fail-closed stop when recovery is impossible.
    """
    sid = data.get("session_id")
    state = session_state.load(sid)
    if state.get("startup_loaded") is False:
        return _stop("Boswell was not loaded at SessionStart; this prompt cannot proceed safely.")
    cached = session_state.load_startup_cache(sid)
    if not state.get("startup_loaded") or cached is None:
        cached, reason = _recover_startup(sid, state)
        if cached is None:
            return _stop(
                "Boswell startup continuity is missing for this session and "
                f"recovery failed; this prompt cannot proceed safely: {reason}"
            )
        return opening_briefing.with_recovery(
            data, _recovered_context("UserPromptSubmit", sid, state, cached, max_chars=max_chars))
    if state.pop("orientation_pending", None):
        session_state.save(sid, state)
        return opening_briefing.with_recovery(
            data, _recovered_context("UserPromptSubmit", sid, state, cached, max_chars=max_chars))
    return None


def _prompt_text(data: dict) -> str:
    for key in ("prompt", "user_prompt", "content"):
        value = data.get(key)
        if isinstance(value, str):
            return value
    return ""


def _automatic_context_candidate(item: object, rank: int = 0) -> dict | None:
    """Return a slim high-confidence candidate or abstain.

    This deliberately requires an absolute semantic distance where one exists.
    General Boswell search ranks the best available rows even when all are
    poor; rank alone is not sufficient evidence for automatic context injection.

    BUT /v2/search is hybrid RRF and `distance` ONLY ships on rows that came
    through the vector leg — a row matched purely by BM25 carries `bm25_rank`
    and no distance at all (verified live against the endpoint 2026-08-04).
    Requiring a float therefore discarded every lexical hit, including top-
    ranked ones: for the probe query "boswell hooks dispatcher" the single most
    relevant row was lexical and was being silently dropped. Admit lexical rows
    only at the very top of the ranking, where BM25 is strong signal.
    """
    if not isinstance(item, dict):
        return None
    import memory_cards
    card=memory_cards.card_of(item)
    if 'card' in item and card is None:
        return None
    try:
        distance = float(item.get("distance"))
    except (TypeError, ValueError):
        distance = None
    if distance is None:
        if rank >= AUTO_CONTEXT_LEXICAL_TOP_N:
            return None
        if item.get("rrf_score") is None and item.get("reranked_score") is None:
            return None
        distance = float(AUTO_CONTEXT_MAX_DISTANCE)  # nominal, for the slim row
    elif distance > AUTO_CONTEXT_MAX_DISTANCE:
        return None

    content_type = str(item.get("content_type") or "memory").lower()
    if content_type in AUTO_CONTEXT_EXCLUDED_TYPES:
        return None

    content = str(item.get("content") or "")
    try:
        metadata = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        metadata = {}
    if isinstance(metadata, dict):
        if str(metadata.get("biographical_weight") or "").lower() == "low":
            return None
        if str(metadata.get("user_participation") or "").lower() in {
            "agent_only", "minimal",
        }:
            return None
        if str(metadata.get("curation_stage") or "").lower() == "agent_outcome_v1":
            return None

    if card is not None:
        return {'card':card,'recorded':item.get('created_at'),'branch':item.get('branch'),'distance':round(distance,4)}
    return {
        "message": item.get("message"),
        "branch": item.get("branch"),
        "content_type": item.get("content_type"),
        "blob_hash": item.get("blob_hash"),
        "distance": round(distance, 4),
        "content": content[:AUTO_CONTEXT_CONTENT_CHARS],
    }


def _user_prompt(data: dict) -> dict | None:
    gate = prompt_startup_gate(data)
    if gate is not None:
        return gate
    opening = opening_briefing.on_prompt(data)
    if opening is not None:
        return opening
    prompt = _prompt_text(data)
    if not session_state.retrieval_eligible(prompt):
        return None
    sid = data.get("session_id")
    state = session_state.load(sid)
    fingerprint = hashlib.sha256(prompt.strip().encode("utf-8")).hexdigest()
    if fingerprint == state.get("last_prompt_fingerprint"):
        return None
    try:
        response = boswell_client.search(prompt, limit=5)
    except boswell_client.BoswellUnavailable as exc:
        return _stop(f"Boswell retrieval failed; substantive work is halted: {exc}")
    results = response.get("results") or []
    import installation_health
    installation_health.note('retrieval', data)
    slim = []
    for rank, item in enumerate(results):
        row = _automatic_context_candidate(item, rank)
        if row is None:
            continue
        slim.append(row)
        _remember_read_tokens(state, json.dumps(row, ensure_ascii=False))
        if len(slim) >= AUTO_CONTEXT_MAX_RESULTS:
            break
    state["last_prompt_fingerprint"] = fingerprint
    state["last_prompt_tokens"] = sorted(session_state.tokens(prompt))[:250]
    state["last_retrieval"] = slim
    state["last_retrieval_at"] = time.time()
    session_state.save(sid, state)
    if not slim:
        return None
    import memory_cards
    text = memory_cards.context("BOSWELL RELEVANT MEMORIES for the current human prompt:",slim)
    return _context("UserPromptSubmit", text)


def _tool_name(data: dict) -> str:
    return str(data.get("tool_name") or "")


def _tool_input(data: dict) -> dict:
    value = data.get("tool_input")
    return value if isinstance(value, dict) else {}


def _oversized_apply_patch_deletes(data: dict) -> list[tuple[Path, int]]:
    if _tool_name(data) != "apply_patch":
        return []
    command = _tool_input(data).get("command")
    if not isinstance(command, str):
        return []
    cwd_value = data.get("cwd")
    cwd = Path(cwd_value) if isinstance(cwd_value, str) and cwd_value else Path.cwd()
    oversized = []
    for line in command.splitlines():
        if not line.startswith(APPLY_PATCH_DELETE_PREFIX):
            continue
        path_text = line[len(APPLY_PATCH_DELETE_PREFIX):]
        if not path_text:
            continue
        try:
            path = Path(path_text)
            if not path.is_absolute():
                path = cwd / path
            size = path.stat().st_size
        except (OSError, ValueError):
            continue
        if size > MAX_APPLY_PATCH_DELETE_BYTES:
            oversized.append((path, size))
    return oversized


def _pre_tool(data: dict) -> dict | None:
    tool = _tool_name(data)
    sid = data.get("session_id")
    state = session_state.load(sid)
    requires_startup = tool in MATERIAL_TOOLS or "boswell_commit" in tool
    durable_startup = session_state.load_startup_cache(sid) is not None
    if requires_startup and (not state.get("startup_loaded") or not durable_startup):
        if state.get("startup_loaded") is False:
            return _deny(
                "Boswell startup continuity is incomplete for this session. "
                "Load continuity before acting."
            )
        cached, reason = _recover_startup(
            sid, state, timeout=PRE_TOOL_RECOVERY_TIMEOUT)
        if cached is None:
            return _deny(
                "Boswell startup continuity is incomplete for this session and "
                f"recovery failed ({reason}). Load continuity before acting."
            )
        # The receipt itself belongs in the model context; deliver it on the
        # next prompt rather than inside a tool-permission decision.
        state["orientation_pending"] = True
        session_state.save(sid, state)

    oversized_deletes = _oversized_apply_patch_deletes(data)
    if oversized_deletes:
        rendered = ", ".join(
            f"{path} ({size} bytes)"
            for path, size in oversized_deletes[:3]
        )
        if len(oversized_deletes) > 3:
            rendered += f", plus {len(oversized_deletes) - 3} more"
        return _deny(
            "Oversized apply_patch deletion blocked: Codex legacy transcripts embed "
            "the entire deleted file body and can exhaust process memory. "
            f"Blocked target(s): {rendered}. Verify the exact target, then use a "
            "platform-native filesystem deletion that does not capture file content; "
            "do not retry with apply_patch."
        )

    if tool in {"Bash", "shell_command"}:
        try:
            import git_guard
            normalized = dict(data)
            normalized["tool_name"] = "Bash"
            decision = git_guard.evaluate(normalized)
            if decision:
                return decision
        except Exception:
            pass

    if "boswell_commit" in tool:
        payload_text = json.dumps(_tool_input(data), ensure_ascii=False)
        if CORRECTIVE_RE.search(payload_text):
            target = set(_substantive_read_words(payload_text))
            evidence = set(state.get("boswell_read_tokens") or [])
            generic = {
                "correct", "correction", "corrected", "supersede", "supersedes",
                "superseded", "wrong", "incorrect", "mistaken", "replace",
                "replaced", "owner", "ownership", "wrong_fact", "right_fact",
                "message", "content", "branch", "memory",
            }
            overlap = {t for t in target & evidence if len(t) >= 5 and t not in generic}
            if len(overlap) < 2:
                return _deny(
                    "Corrective Boswell write blocked: no matching Boswell read exists in this "
                    "session. Search or recall the fact being corrected, verify its current state, "
                    "then retry the commit."
                )
    return None


def _response_text(data: dict) -> str:
    for key in ("tool_response", "tool_result", "response"):
        if key in data:
            try:
                return json.dumps(data[key], ensure_ascii=False)[:6000]
            except Exception:
                return str(data[key])[:6000]
    return ""


def _substantive_read_words(text: str):
    """Words useful for a corrective match, excluding IDs, paths and numbers."""
    for match in session_state.TOKEN_RE.finditer(text):
        word = match.group().lower().strip(".:/-")
        if 5 <= len(word) <= 64 and all(part.isalpha() for part in word.split("-")):
            yield word


def _remember_read_tokens(state: dict, text: str) -> None:
    # Dict insertion order keeps recently read words, including rare words from
    # a late read. Sorting a mixed ledger used to keep 1,000 numeric/hash tokens
    # and discard every word from a real read in a long Codex session.
    previous = state.get("boswell_read_tokens") or []
    recent: dict[str, None] = {}
    if isinstance(previous, list):
        for raw in previous[-READ_EVIDENCE_LIMIT:]:
            if isinstance(raw, str):
                for word in _substantive_read_words(raw):
                    recent.pop(word, None)
                    recent[word] = None
    for word in _substantive_read_words(text):
        recent.pop(word, None)
        recent[word] = None
        if len(recent) > READ_EVIDENCE_LIMIT:
            del recent[next(iter(recent))]
    state["boswell_read_tokens"] = list(recent)


def _boswell_fact_text(data: dict) -> str:
    """Extract returned fact bodies, never a search query or MCP error echo."""
    if data.get("isError") is True or data.get("is_error") is True:
        return ""
    response = next((data[key] for key in ("tool_response", "tool_result", "response")
                     if key in data), None)
    parts: list[str] = []
    remaining = READ_FACT_SCAN_CHARS
    visited = 0

    def visit(value: object, *, envelope: bool = False) -> None:
        nonlocal remaining, visited
        if remaining <= 0 or visited >= READ_FACT_SCAN_NODES:
            return
        visited += 1
        if isinstance(value, dict):
            if (value.get("isError") is True or value.get("is_error") is True
                    or value.get("error") or value.get("status") in ("error", "failed")):
                return
            if value.get("type") == "text" and "text" in value:
                visit(value["text"], envelope=True)
                return
            # Structured MCP content is authoritative when present. The text
            # sibling often serializes the entire search envelope, including
            # its echoed query, and must not become corrective evidence.
            if value.get("structuredContent"):
                visit(value["structuredContent"], envelope=True)
                return
            if "results" in value:
                visit(value["results"])
                return
            for key in ("result", "entries", "items", "commits", "records",
                        "memories", "content", "message", "text", "body",
                        "summary", "description", "context", "narrative"):
                if key in value:
                    visit(value[key], envelope=key == "result")
        elif isinstance(value, list):
            for item in value:
                visit(item, envelope=envelope)
                if remaining <= 0 or visited >= READ_FACT_SCAN_NODES:
                    break
        elif isinstance(value, str):
            stripped = value.lstrip()
            if envelope and stripped.startswith(("{", "[")):
                if len(value) > READ_FACT_JSON_CHARS:
                    return  # A too-large envelope needs a targeted read.
                try:
                    parsed = json.loads(value)
                    if isinstance(parsed, list) or (isinstance(parsed, dict) and
                            any(key in parsed for key in (
                                "query", "results", "structuredContent", "content",
                                "result", "isError", "error", "message"))):
                        visit(parsed)
                        return
                except json.JSONDecodeError:
                    pass
            clipped = value[:remaining]
            parts.append(clipped)
            remaining -= len(clipped)

    visit(response, envelope=isinstance(response, str))
    return " ".join(parts)


def _add_read_tokens(state: dict, data: dict) -> None:
    """Fold one Boswell read into the corrective-gate evidence ledger, in place."""
    if not READ_TOOL_RE.search(_tool_name(data)):
        return
    facts = _boswell_fact_text(data)
    if facts:
        _remember_read_tokens(state, facts)


def record_read(data: dict) -> None:
    """Record a Boswell read for a runtime whose PostToolUse is not _post_tool.

    The Claude adapter runs this module's _pre_tool first (the shared continuity
    lane), and that lane includes the corrective-write check against
    boswell_read_tokens. But Claude's PostToolUse fed only readstate, a separate
    ledger, so boswell_read_tokens stayed empty for the whole session and EVERY
    corrective boswell_commit from Claude Code was refused, however much the
    agent had read first. Found 2026-09-11 when a fleet-sync correction could not
    be committed after three reads. The gate and its evidence must come from the
    same ledger.
    """
    if not READ_TOOL_RE.search(_tool_name(data)):
        return
    sid = data.get("session_id")
    state = session_state.load(sid)
    _add_read_tokens(state, data)
    session_state.save(sid, state)


def _post_tool(data: dict) -> None:
    sid = data.get("session_id")
    state = session_state.load(sid)
    tool = _tool_name(data)
    inp = _tool_input(data)
    now = time.time()
    if tool in MUTATION_TOOLS:
        mutations = list(state.get("mutations") or [])
        mutations.append({"tool": tool, "path": inp.get("path") or inp.get("file_path"), "at": now})
        state["mutations"] = mutations[-200:]
    _add_read_tokens(state, data)
    if tool in {"Bash", "shell_command"}:
        command = str(inp.get("command") or "")
        response = _response_text(data)
        if VERIFY_RE.search(command) and not FAILURE_RE.search(response):
            checks = list(state.get("verifications") or [])
            checks.append({"command": command[:500], "at": now})
            state["verifications"] = checks[-100:]
    if now - float(state.get("last_heartbeat", 0)) >= HEARTBEAT_SECONDS:
        # Advance the throttle on failure too: a capture that cannot succeed
        # must not re-run on every tool call. A budget-bounded partial capture
        # comes due again after about a minute so a long backlog catches up.
        state["last_heartbeat"] = now
        try:
            card = transcript_spool.capture(data, "heartbeat")
            if isinstance(card, dict) and card.get("complete") is False:
                state["last_heartbeat"] = now - HEARTBEAT_SECONDS + 60
        except Exception:
            pass
    session_state.save(sid, state)


def _pre_compact(data: dict) -> dict:
    import compaction_progress
    try:
        compaction_progress.prepare(data)
        import installation_health
        installation_health.note('checkpoint', data)
    except compaction_progress.TranscriptTooLarge as exc:
        # A size limit must not block compaction (Codex honours continue:false
        # here). prepare() already recorded the marker that SessionStart reports.
        # Return exactly where 2.4.8 returned, touching no shared session state.
        return {"continue": True, "systemMessage": f"Boswell progress checkpoint skipped before compaction: {exc}."}
    except Exception as exc:
        return _stop(f"Boswell progress checkpoint failed before compaction: {exc}")
    sid = data.get("session_id")
    state = session_state.load(sid)
    state["precompact_at"] = time.time()
    state["precompact_trigger"] = data.get("trigger")
    session_state.save(sid, state)
    try:
        transcript_spool.capture(data, "precompact")
    except Exception:
        pass
    return {"continue": True, "systemMessage": "Boswell evidence-backed progress checkpoint saved before compaction."}


def _restore_progress(data, event):
    import compaction_progress
    try:
        text=compaction_progress.restore(data)
        if text and text!=compaction_progress.SIZE_NOTICE:
            import installation_health
            installation_health.note('restore', data)
        return _context(event,text) if text else None
    except Exception as exc:
        return _stop(f"Boswell progress restoration failed: {exc}")


def _recover_progress(data, event, result):
    """Recover a missed compact callback without replaying startup or guards."""
    if event=='UserPromptSubmit' and result and (
        result.get('continue') is False or result.get('decision')=='block'):
        return result
    import compaction_progress
    output=(result or {}).get('hookSpecificOutput') or {}
    existing=output.get('additionalContext') or ''
    try:
        text=compaction_progress.restore(data,after_compaction=True,
            max_context=compaction_progress.MAX_CONTEXT-len(existing)-2)
    except Exception as exc:
        compaction_progress.audit(data,event,'recovery_error',error=type(exc).__name__)
        reason=f'Boswell progress recovery failed: {exc}'
        return _deny(reason) if event=='PreToolUse' else _stop(reason)
    if text is None:return result
    import installation_health
    installation_health.note('restore', data)
    recovered=dict(result or {})
    recovered['hookSpecificOutput']={**output,'hookEventName':event,
        'additionalContext':text+('\n\n'+existing if existing else '')}
    compaction_progress.audit(data,event,'recovered')
    return recovered


def _post_compact(data: dict) -> dict | None:
    cached = session_state.load_startup_cache(data.get("session_id"))
    if not cached:
        return _stop("Boswell orientation cache is missing after compaction.")
    # PostCompact cannot deliver additionalContext. Validate without consuming;
    # SessionStart(source=compact) owns the model-visible one-shot delivery.
    import compaction_progress
    try:
        compaction_progress.restore(data, consume=False)
    except Exception as exc:
        return _stop(f"Boswell progress restoration failed: {exc}")
    return None


def _subagent_start(data: dict) -> dict | None:
    cached = session_state.load_startup_cache(data.get("session_id"))
    if not cached:
        return None
    projection = {
        "sacred_manifest": cached.get("sacred_manifest"),
        "recent_thread": (cached.get("recent_thread") or [])[:3],
    }
    text = "BOSWELL MINIMAL SUBAGENT CONTEXT:\n" + json.dumps(projection, ensure_ascii=False)
    return _context("SubagentStart", text)


def _subagent_stop(data: dict) -> None:
    sid = data.get("session_id")
    state = session_state.load(sid)
    handoffs = list(state.get("subagent_handoffs") or [])
    handoffs.append({"agent_id": data.get("agent_id"), "agent_type": data.get("agent_type"), "at": time.time()})
    state["subagent_handoffs"] = handoffs[-50:]
    session_state.save(sid, state)


def _stop_event(data: dict) -> dict | None:
    opening = opening_briefing.on_stop(data)
    if opening is not None:
        return opening
    sid = data.get("session_id")
    state = session_state.load(sid)
    try:
        transcript_spool.capture(data, "stop")
    except Exception:
        pass
    try:
        # Above the no-mutation return: proposal turns usually edit nothing.
        # Shadow mode logs what an unread match would have been; never blocks.
        import prior_art
        prior_art.launch_shadow(data, "codex")
    except Exception:
        pass
    mutations = list(state.get("mutations") or [])
    closed = int(state.get("closed_mutation_seq", 0))
    if len(mutations) <= closed:
        return None
    turn_id = str(data.get("turn_id") or "unknown-turn")
    gated = set(state.get("gated_turns") or [])
    latest_mutation = max(float(m.get("at", 0)) for m in mutations[closed:])
    verified_after = any(float(v.get("at", 0)) >= latest_mutation for v in state.get("verifications") or [])
    if not verified_after and turn_id not in gated:
        gated.add(turn_id)
        state["gated_turns"] = sorted(gated)[-100:]
        session_state.save(sid, state)
        return _stop(
            "Boswell completion gate: files changed in this turn without recorded verification. "
            "Run the relevant tests/lint/build, report any unverified files explicitly, then stop again."
        )
    state["closed_mutation_seq"] = len(mutations)
    session_state.save(sid, state)
    return None


ROUTES = {
    "SessionStart": _session_start,
    "UserPromptSubmit": _user_prompt,
    "PreToolUse": _pre_tool,
    "PostToolUse": _post_tool,
    "PreCompact": _pre_compact,
    "PostCompact": _post_compact,
    "SubagentStart": _subagent_start,
    "SubagentStop": _subagent_stop,
    "Stop": _stop_event,
}


def main() -> int:
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    data = _input()
    handler = ROUTES.get(event)
    if handler is None:
        return 0
    import compaction_progress
    traced=event in {'SessionStart','PreCompact','PostCompact'}
    if traced:compaction_progress.audit(data,event,'entered',source=data.get('source'))
    try:
        import tenant_binding
        tenant_binding.bind_session(data, create=event == 'SessionStart')
        result=handler(data)
        if event in {'UserPromptSubmit','PreToolUse'}:
            result=_recover_progress(data,event,result)
        _emit(result)
        if traced:compaction_progress.audit(data,event,'emitted' if result else 'no_output')
    except Exception as exc:
        if traced:compaction_progress.audit(data,event,'error',error=type(exc).__name__)
        if isinstance(exc, tenant_binding.TenantBindingError):
            # Identity failures are never eligible for the diagnostic fail-open
            # override: old context cannot be rebound to another credential.
            if event == 'PreToolUse':
                _emit({'hookSpecificOutput': {'hookEventName': event,
                    'permissionDecision': 'deny', 'permissionDecisionReason': str(exc)}})
            else:
                _emit({'continue': False, 'stopReason': str(exc)})
            return 2
        if event in {"SessionStart", "UserPromptSubmit", "PostCompact"}:
            _emit(_stop(f"Boswell {event} hook failed: {type(exc).__name__}"))
        elif event == "PreToolUse":
            _emit(_deny(f"Boswell governance hook failed: {type(exc).__name__}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


