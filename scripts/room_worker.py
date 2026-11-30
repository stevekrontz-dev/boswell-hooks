"""Explicit scripted candidate entrypoint; never imports installed Hooks."""
from room_workers.worker import main

if __name__ == '__main__':
    raise SystemExit(main())
