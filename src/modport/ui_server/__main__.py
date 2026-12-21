"""CLI entry point for `python -I -m modport.ui_server --mode desktop|web ...`."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import threading
from typing import Callable

import click

from .app import UvicornServerHandle, create_app


def _detach_parent_liveness_pipe() -> Callable[[], None]:
    """Move parent-liveness stdin pipe off fd 0 / STD_INPUT_HANDLE so child processes never inherit it."""
    try:
        in_fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        def _fallback_wait() -> None:
            while sys.stdin.buffer.read(4096):
                pass

        return _fallback_wait

    parent_fd = os.dup(in_fd)
    os.set_inheritable(parent_fd, False)
    null_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null_fd, in_fd)
    finally:
        os.close(null_fd)
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetStdHandle(-10, msvcrt.get_osfhandle(in_fd))
        except Exception:
            pass

    def _wait_for_parent_close() -> None:
        try:
            while True:
                chunk = os.read(parent_fd, 4096)
                if not chunk:
                    break
        except OSError:
            pass
        finally:
            try:
                os.close(parent_fd)
            except OSError:
                pass

    return _wait_for_parent_close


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
        wait_parent_eof = _detach_parent_liveness_pipe()
        from ..desktop_service import DesktopApplication

        application = DesktopApplication(root)
        if callable(getattr(application, "reconcile_incomplete_creations", None)):
            threading.Thread(
                target=application.reconcile_incomplete_creations,
                name="ui-server-startup-reconcile",
                daemon=True,
            ).start()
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
            git_installer = getattr(application, "git_installer", None)
            if git_installer is not None:
                git_installer.shutdown()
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
                wait_parent_eof()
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
