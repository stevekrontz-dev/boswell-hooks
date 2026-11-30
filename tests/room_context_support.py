"""Synthetic wire fixtures, never production identities or credentials."""
from __future__ import annotations

import hashlib
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))


def uid(number):
    return str(uuid.UUID(int=number))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def rehash(value):
    value["context_hash"] = hashlib.sha256(canonical({key: value[key] for key in (
        "contract", "authority", "actor_binding", "rule_context", "room_record",
    )})).hexdigest()
    return value


def briefing(*, room=True, nonce=None):
    manifest = {"mission": "Keep the tenant's standing rules intact. Café ☀", "rules": ["Preserve explicit boundaries."]}
    core = {"id": uid(10), "tenant_id": uid(1), "meeting_id": None, "kind": "shared_core",
            "parent_revision_id": None, "actor_principal_id": uid(20), "actor_membership_id": uid(21),
            "ordinal": 1, "created_at": "2026-09-06T05:00:00+00:00", "manifest": manifest,
            "manifest_hash": hashlib.sha256(canonical(manifest)).hexdigest(),
            "working_defaults": {"pace": "steady", "working_format": "conversation"},
            "reason": "Synthetic owner publication", "manifest_update": {
                "base_blob_hash": None, "changed_paths": [], "confirmed": False, "reason": ""}}
    adoption = {"id": uid(11), "tenant_id": uid(1), "meeting_id": uid(4), "kind": "adoption",
                "parent_revision_id": None, "actor_principal_id": uid(22), "actor_membership_id": uid(23),
                "ordinal": 2, "created_at": "2026-09-06T05:01:00+00:00", "settings": {"pace": "unhurried"},
                "reason": "Synthetic host adoption", "base_core_revision_id": uid(10)}
    value = {"contract": "room-briefing/1-local-candidate", "authority": "authenticated-local-candidate-not-v6-signed-assembly",
             "request_id": uid(30), "request_nonce": nonce or uid(31), "issued_at": "2026-09-06T05:02:00+00:00",
             "actor_binding": {"tenant_id": uid(1), "principal_id": uid(2), "membership_id": uid(3),
                               "credential_source": "api_key", "credential_scopes": ["workspace:read", "workspace:write"]},
             "rule_context": {"contract": "room-rules/1-local-candidate", "authority": "authenticated-server-candidate-not-v6-signed-assembly",
                              "shared_core": core, "room": {"id": uid(4) if room else None,
                                  "status": "deliberating" if room else None, "active": room,
                                  "revision": adoption if room else None},
                              "effective_working_settings": {**core["working_defaults"], **(adoption["settings"] if room else {})}},
             "room_record": {"id": uid(4), "title": "Synthetic room", "purpose": "Examine evidence together.",
                             "evidence_digest": "a" * 64, "current_resolution_id": None,
                             "artifacts_path": "/v2/meetings/" + uid(4) + "/artifacts",
                             "events_path": "/v2/meetings/" + uid(4) + "/events"} if room else None}
    return rehash(value)


def event(name="SessionStart", **changes):
    return {"hook_event_name": name, "host_id": "synthetic-host", "session_id": "raw/session:1",
            "render_epoch": uid(40), "source": "startup", "fresh_session": name == "SessionStart", **changes}
