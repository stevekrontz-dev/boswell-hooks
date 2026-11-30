"""Explicit local-only GET transport. No legacy configuration, cache, or retries."""
from __future__ import annotations

import hashlib
import http.client
import re
import stat
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .contract import (
    CONTRACT,
    WIRE_LIMIT,
    RoomContextError,
    canonical,
    decode_and_validate,
    exact_object,
    identifier,
    require,
    strict_json,
)

TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Config:
    origin: str
    credential_file: Path
    state_root: Path
    room_id: str | None


@dataclass(frozen=True)
class Credential:
    token: str = field(repr=False)
    fingerprint: str


def read_regular(path, maximum):
    """Bound explicit inputs and refuse symlinks/non-files; never echo their contents."""
    try:
        require(path.is_absolute() and not path.is_symlink(), "ROOM_CONFIG_INVALID")
        info = path.stat()
        require(stat.S_ISREG(info.st_mode) and info.st_size <= maximum, "ROOM_CONFIG_INVALID")
        with path.open("rb") as stream:
            raw = stream.read(maximum + 1)
        require(len(raw) <= maximum, "ROOM_CONFIG_INVALID")
        return raw
    except OSError as error:
        raise RoomContextError("ROOM_CONFIG_UNAVAILABLE") from error


def load_config(path):
    require(type(path) is str, "ROOM_CONFIG_INVALID")
    value = strict_json(read_regular(Path(path), 16384), maximum=16384)
    exact_object(value, ("candidate", "origin", "credential_file", "state_root", "selection"))
    require(value["candidate"] == CONTRACT, "ROOM_CONFIG_INVALID")
    origin = value["origin"]
    require(type(origin) is str and len(origin) <= 100, "ROOM_CONFIG_INVALID")
    try:
        parsed = urlsplit(origin)
        port = parsed.port
        host = parsed.hostname
        require(parsed.scheme == "http" and host in {"127.0.0.1", "::1"}
                and type(port) is int and 1 <= port <= 65535 and not parsed.username
                and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment,
                "ROOM_CONFIG_INVALID")
        require(origin == "http://" + ("[::1]" if host == "::1" else host) + ":" + str(port), "ROOM_CONFIG_INVALID")
    except ValueError as error:
        raise RoomContextError("ROOM_CONFIG_INVALID") from error
    for key in ("credential_file", "state_root"):
        require(type(value[key]) is str and len(value[key]) <= 4096 and "\x00" not in value[key], "ROOM_CONFIG_INVALID")
        require(Path(value[key]).is_absolute(), "ROOM_CONFIG_INVALID")
    selection = value["selection"]
    exact_object(selection, ("mode", "meeting_id"))
    require(selection["mode"] in ("room", "shared_core"), "ROOM_CONFIG_INVALID")
    identifier(selection["meeting_id"], nullable=selection["mode"] == "shared_core")
    require(selection["mode"] != "shared_core" or selection["meeting_id"] is None, "ROOM_CONFIG_INVALID")
    return Config(origin, Path(value["credential_file"]), Path(value["state_root"]), selection["meeting_id"])


def load_credential(config):
    raw = read_regular(config.credential_file, 16384)
    try:
        token = raw.decode("ascii")
    except UnicodeError as error:
        raise RoomContextError("ROOM_CREDENTIAL_INVALID") from error
    # A secret file may have one line terminator, never embedded headers or spaces.
    token = token.removesuffix("\n").removesuffix("\r")
    require(re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token) is not None, "ROOM_CREDENTIAL_INVALID")
    fingerprint = hashlib.sha256(canonical(["room-briefing-connection/1", config.origin, token])).hexdigest()
    return Credential(token, fingerprint)


def fetch_briefing(config, credential, *, expected_actor=None):
    """One exact authenticated GET. Neither input events nor prompt text are accepted."""
    nonce = str(uuid.uuid4())
    parsed = urlsplit(config.origin)
    path = "/v2/rules/briefing"
    if config.room_id is not None:
        path += "?meeting_id=" + config.room_id
    connection = None
    started = time.monotonic()
    try:
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=TIMEOUT_SECONDS)
        connection.request("GET", path, headers={
            "Authorization": "Bearer " + credential.token,
            "Accept": "application/json", "Accept-Encoding": "identity", "Cache-Control": "no-store",
            "X-Boswell-Context-Contract": CONTRACT, "X-Boswell-Request-Nonce": nonce,
        })
        response = connection.getresponse()
        require(response.status == 200, "ROOM_BRIEFING_UNAVAILABLE")
        headers = {}
        singletons = {"content-type", "cache-control", "x-request-id", "content-length", "content-encoding", "transfer-encoding"}
        for key, content in response.getheaders():
            key = key.lower()
            require(key not in singletons or key not in headers)
            headers[key] = content
        require(headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json")
        require("no-store" in {piece.strip().lower() for piece in headers.get("cache-control", "").split(",")})
        require(headers.get("content-encoding", "identity").lower() == "identity")
        require("transfer-encoding" not in headers or headers["transfer-encoding"].lower() == "chunked")
        if "content-length" in headers:
            require(re.fullmatch(r"[0-9]+", headers["content-length"]) is not None)
            require(int(headers["content-length"]) <= WIRE_LIMIT and "transfer-encoding" not in headers)
        chunks = []
        size = 0
        while True:
            require(time.monotonic() - started <= TIMEOUT_SECONDS, "ROOM_BRIEFING_UNAVAILABLE")
            chunk = response.read1(WIRE_LIMIT + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            require(size <= WIRE_LIMIT)
        require("content-length" not in headers or size == int(headers["content-length"]))
        value = decode_and_validate(b"".join(chunks), nonce=nonce, room_id=config.room_id, expected_actor=expected_actor)
        require(headers.get("x-request-id") == value["request_id"])
        return value
    except (OSError, http.client.HTTPException) as error:
        raise RoomContextError("ROOM_BRIEFING_UNAVAILABLE") from error
    finally:
        if connection is not None:
            connection.close()
