"""Public `modport` / `modport-tui` entry point launching the Textual TUI."""

from __future__ import annotations

import sys
from typing import Sequence

import click

from .app import ModPortTuiApp
from .backend import TuiBackend
from .paths import resolve_shared_data_root
from .terminal_io import posix_ixon_disabled


@click.command(
    name="modport-tui",
    context_settings={"help_option_names": ["-h", "--help"]},
    help="ModPort interactive Terminal UI (TUI) for headless/SSH & desktop-shared migration workflows.",
)
@click.option(
    "--data-root",
    default=None,
    help="Override shared ModPort application data root (defaults to standard Desktop/TUI data directory).",
)
@click.option(
    "--run",
    "run_id",
    default=None,
    help="Focus a specific migration instance ID on startup.",
)
@click.option(
    "--lang",
    type=click.Choice(("zh-CN", "en"), case_sensitive=False),
    default=None,
    help="Override interface language (zh-CN or en).",
)
def _tui_command(
    data_root: str | None,
    run_id: str | None,
    lang: str | None,
) -> int:
    resolved_root = resolve_shared_data_root(data_root)
    backend = TuiBackend(resolved_root, language=lang)
    try:
        if lang:
            backend.set_language(lang)
        with posix_ixon_disabled():
            app = ModPortTuiApp(backend, initial_run_id=run_id)
            result = app.run()
        return 0 if result is None else int(result)
    finally:
        backend.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # Internal CI maintenance compatibility (`modport wiki harvest-inbox` / `modport wiki build-pack`)
    if args and args[0] == "wiki":
        from ..cli import main as internal_cli_main

        return internal_cli_main(args)
    try:
        rv = _tui_command.main(args=args, prog_name="modport-tui", standalone_mode=False)
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        return int(exc.exit_code)
    return 0 if rv is None else int(rv)


if __name__ == "__main__":
    raise SystemExit(main())
