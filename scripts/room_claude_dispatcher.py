"""Explicit candidate launcher. Does not import the installed Claude dispatcher."""
from room_context.dispatcher import main

if __name__ == "__main__":
    raise SystemExit(main("claude"))
