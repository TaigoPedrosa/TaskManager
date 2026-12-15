import json
import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import web_app
from taskmanager.cli.common import (
    _get_root,
    _is_loopback,
    _live_web_record,
    _pid_alive,
    _process_start,
    _read_web_record,
    _refuse_pre_lifecycle,
    _stderr,
    _web_record,
)
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.monitor import Clock, SystemClock


def _port_binds_as_uvicorn_does(host: str, port: int) -> bool:
    import socket

    # uvicorn's loop binds every getaddrinfo result with SO_REUSEADDR (posix, not cygwin) and
    # IPV6_V6ONLY, skipping a family the kernel cannot open; a bare bind would refuse a TIME-WAIT port.
    reuse = os.name == "posix" and sys.platform != "cygwin"
    try:
        infos = socket.getaddrinfo(
            host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, socket.AI_PASSIVE
        )
    except OSError:
        return False
    bound = False
    for family, kind, proto, _canon, address in infos:
        try:
            sock = socket.socket(family, kind, proto)
        except OSError:
            continue
        with sock:
            try:
                if reuse:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind(address)
            except OSError:
                return False
        bound = True
    return bound


def _find_available_port(host: str, starting_port: int, max_attempts: int = 20) -> int:
    for p in range(starting_port, starting_port + max_attempts):
        if _port_binds_as_uvicorn_does(host, p):
            return p
    raise RuntimeError(
        f"Could not find an available port in range {starting_port}..{starting_port + max_attempts}"
    )


# The server answers only after its first estate build, which a large estate takes seconds over.
_WEB_READY_SECONDS = 60.0


_WEB_STOP_SECONDS = 5.0


_WEB_LOG_TAIL = 20


def _checked_web_root(host: str, path: Path | None, expose: bool) -> Path:
    # The Host pin stops a browser, not a script: any client that reaches the port can send
    # `Host: localhost` and then add and run a verification command.
    if not expose and not _is_loopback(host):
        _stderr.print(
            f"[red]--host {escape(host)} serves the estate with no authentication: any machine "
            "that reaches it can read every node and run commands through its verifications. "
            "Pass --expose to serve it anyway.[/red]"
        )
        raise typer.Exit(code=1)

    root = _get_root(path)
    _refuse_pre_lifecycle(root)
    with DatabaseManager(root / ".taskmanager") as db_mgr:
        initialized = db_mgr.is_initialized()
    if not initialized:
        _stderr.print(
            f"[red]Error:[/red] TaskManager is not initialized in {root}. Run 'tm init' first."
        )
        raise typer.Exit(code=1)
    return root


def _open_browser_soon(url: str) -> None:
    import threading
    import webbrowser

    def _open() -> None:
        time.sleep(0.6)
        webbrowser.open(url)

    threading.Thread(target=_open, daemon=True).start()


def _run_web_server(
    host: str, port: int, open_browser: bool, path: Path | None, expose: bool
) -> None:
    import uvicorn

    from taskmanager.web.app import create_app

    root = _checked_web_root(host, path, expose)

    actual_port = _find_available_port(host, port)
    if actual_port != port:
        print(f"[yellow]Port {port} in use, auto-switched to port {actual_port}[/yellow]")

    netloc = f"[{host}]:{actual_port}" if ":" in host else f"{host}:{actual_port}"
    server_url = f"http://{netloc}"
    print(
        "[green]Starting TaskManager Web Visualizer at[/green] "
        f"[bold cyan]{escape(server_url)}[/bold cyan]"
    )
    print(f"[dim]Live WebSocket connected at ws://{escape(netloc)}/ws[/dim]")

    if open_browser:
        _open_browser_soon(server_url)

    fastapi_app = create_app(root, host=host, port=actual_port)
    _web_record(root).write_text(
        json.dumps({"pid": os.getpid(), "url": server_url, "started": _process_start(os.getpid())})
    )
    try:
        uvicorn.run(fastapi_app, host=host, port=actual_port, log_level="warning")
    finally:
        record = _read_web_record(root)
        if record is not None and record["pid"] == os.getpid():
            _web_record(root).unlink(missing_ok=True)


def _web_child_command(host: str, port: int, root: Path, expose: bool) -> list[str]:
    return [
        sys.executable,
        "-c",
        "from taskmanager.cli.main import main; main()",
        "web",
        "--host",
        host,
        "--port",
        str(port),
        "-C",
        str(root),
        "--no-open",
        *(["--expose"] if expose else []),
    ]


def _web_answers(url: str) -> bool:
    import httpx

    try:
        return httpx.get(url + "/", timeout=1.0).status_code == 200
    except httpx.HTTPError:
        return False


def _start_web_background(
    root: Path, command: list[str], clock: Clock | None = None
) -> dict[str, Any]:
    clock = clock or SystemClock()
    log = root / ".taskmanager" / "web.log"
    with log.open("ab") as log_file:
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
        )
    deadline = clock.now() + timedelta(seconds=_WEB_READY_SECONDS)
    while child.poll() is None and clock.now() < deadline:
        record = _read_web_record(root)
        if record is not None and record["pid"] == child.pid and _web_answers(record["url"]):
            return record
        clock.sleep(0.2)
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=_WEB_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    tail = log.read_text(errors="replace").splitlines()[-_WEB_LOG_TAIL:]
    _stderr.print(escape("\n".join(tail)))
    _stderr.print(f"[red]Error:[/red] the web server did not become ready; see {escape(str(log))}")
    raise typer.Exit(code=1)


@web_app.callback(invoke_without_command=True)
def web_callback(
    ctx: typer.Context,
    host: Annotated[str, typer.Option("--host", help="Host address")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Starting port number")] = 6701,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Auto-open browser")
    ] = True,
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
    expose: Annotated[
        bool, typer.Option("--expose", help="Allow a --host other than loopback")
    ] = False,
    background: Annotated[
        bool,
        typer.Option("--bg", "--background", help="Serve from a detached process and return"),
    ] = False,
) -> None:
    """Interactive web visualizer and dashboard."""
    if ctx.invoked_subcommand is not None:
        return
    if not background:
        _run_web_server(host=host, port=port, open_browser=open_browser, path=path, expose=expose)
        return
    root = _checked_web_root(host, path, expose)
    record = _live_web_record(root)
    if record is None:
        record = _start_web_background(root, _web_child_command(host, port, root, expose))
    print(
        f"[green]TaskManager Web Visualizer at[/green] [bold cyan]{escape(record['url'])}[/bold cyan]"
    )
    print(f"pid {record['pid']}, log {escape(str(root / '.taskmanager' / 'web.log'))}")
    if open_browser:
        _open_browser_soon(record["url"])
        time.sleep(1.0)


@web_app.command("stop")
def web_stop(
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
) -> None:
    """Stop the background web server."""
    root = _get_root(path)
    record = _live_web_record(root)
    if record is None:
        _web_record(root).unlink(missing_ok=True)
        print("No background web server is running.")
        return
    pid = record["pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + _WEB_STOP_SECONDS
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _pid_alive(pid):
        _stderr.print(f"[red]Error:[/red] pid {pid} is still running after {_WEB_STOP_SECONDS:g} s")
        raise typer.Exit(code=1)
    _web_record(root).unlink(missing_ok=True)
    print(f"Stopped the web server at {escape(record['url'])} (pid {pid}).")


@web_app.command("export")
def web_export(
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Output static HTML file path")
    ] = Path("spec-dashboard.html"),
    path: Annotated[
        Path | None, typer.Option("--path", "-C", help="Project root directory")
    ] = None,
) -> None:
    """Export standalone self-contained static HTML visualizer."""
    from taskmanager.web.static_export import export_static_html

    root = _get_root(path, must_exist=False)
    _refuse_pre_lifecycle(root)
    with DatabaseManager(root / ".taskmanager") as db_mgr:
        initialized = db_mgr.is_initialized()
    if not initialized:
        _stderr.print(
            f"[red]Error:[/red] TaskManager is not initialized in {root}. Run 'tm init' first."
        )
        raise typer.Exit(code=1)

    exported = export_static_html(root, output)
    print(
        f"[green]Exported static HTML visualizer to[/green] [bold cyan]{exported.resolve()}[/bold cyan]"
    )
