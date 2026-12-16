"""Top-level module entry point (`python -m modport`) launching the ModPort TUI."""

from __future__ import annotations

from .tui.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
