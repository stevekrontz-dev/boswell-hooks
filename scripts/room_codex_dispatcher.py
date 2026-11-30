"""Explicit candidate launcher. Does not import the installed Codex dispatcher."""
from room_context.dispatcher import main

if __name__ == "__main__":
    raise SystemExit(main("codex"))
