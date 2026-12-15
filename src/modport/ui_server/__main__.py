"""CLI entry point for `python -I -m modport.ui_server --mode desktop|web ...`."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import threading

import click

from .app import UvicornServerHandle, create_app


@click.command(
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Unified ModPort desktop and web UI service (FastAPI + Uvicorn + SSE).",
)
@click.option("--mode", type=click.Choice(("desktop", "web")), required=True)
@click.option("--data-root", default=None, help="Absolute desktop data root (--mode desktop).")
@click.option("--token-stdin", is_flag=True, default=False, help="Read 32-byte hex Bearer token from stdin (--mode desktop).")
@click.option("--runs-root", default=None, help="Existing runs directory (--mode web).")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=int, default=0, show_default=True)
@click.option("--password-file", default=None, help="Password file path (--mode web).")
@click.option("--serve-static", is_flag=True, default=False, help="Also serve ui_static/ in desktop dev/E2E mode.")
def _cli(
    mode: str,
    data_root: str | None,
    token_stdin: bool,
    runs_root: str | None,
    host: str,
    port: int,
    password_file: str | None,
    serve_static: bool,
) -> int:
    if mode == "desktop":
        if not data_root:
            raise click.UsageError("--data-root is required in desktop mode")
        if not token_stdin:
            raise click.UsageError("--token-stdin is required in desktop mode")
        root = Path(data_root)
        if not root.is_absolute():
            raise click.UsageError("--data-root must be absolute")
        token = sys.stdin.readline(129).strip()
        from ..desktop_service import DesktopApplication

        application = DesktopApplication(root)
        app = create_app(
            mode="desktop",
            application=application,
            token=token,
            serve_static=serve_static,
        )

        def _cleanup() -> None:
            java_installer = getattr(application, "java_installer", None)
            if java_installer is not None:
                java_installer.shutdown()
            remote_monitor = getattr(application, "remote_monitor", None)
            if remote_monitor is not None:
                remote_monitor.stop()
            github = getattr(application, "github", None)
            if github is not None:
                github.close()

        with UvicornServerHandle(
            app,
            "127.0.0.1",
            port,
            allow_reuse_address=False,
            install_signals=False,
            on_close=_cleanup,
        ) as server:
            def _close_with_parent() -> None:
                while sys.stdin.buffer.read(4096):
                    pass
                server.shutdown()

            threading.Thread(
                target=_close_with_parent,
                name="ui-server-parent-pipe",
                daemon=True,
            ).start()
            print(json.dumps({"port": server.server_port}), flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                server.shutdown()
        return 0

    if not runs_root:
        raise click.UsageError("--runs-root is required in web mode")
    if not password_file:
        raise click.UsageError("--password-file is required in web mode")
    from ..web import serve

    return serve(runs_root, host, port, password_file)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        result = _cli.main(args=args, prog_name="modport-ui-server", standalone_mode=False)
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        return int(exc.exit_code)
    return 0 if result is None else int(result)


if __name__ == "__main__":
    raise SystemExit(main())
