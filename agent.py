"""Compatibility entry point. Prefer `python -m miniagent` or `miniagent`."""

from miniagent.launcher import main

if __name__ == "__main__":
    raise SystemExit(main())
