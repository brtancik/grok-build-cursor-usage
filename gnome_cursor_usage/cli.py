"""Terminal mode (no GTK) to test auth and API."""

import argparse
import json
import os
import sys
import time

from . import __version__
from .cache import CACHE_PATH, write_status_cache
from .constants import REFRESH_INTERVAL_SEC
from .limits import UsageSnapshot
from .service import UsageService

DEFAULT_INTERVAL_SEC = REFRESH_INTERVAL_SEC
_SESSION_ERROR_MARKERS = ("Could not find", "Não achei")


def _refresh(verbose=False):
    snap = UsageService(verbose=verbose).refresh()
    path = write_status_cache(snap)
    return snap, path


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _detach_daemon() -> bool:
    """Fork off the terminal. Parent prints the pid and exits.

    Returns True only in the detached child, which should enter the loop.
    """
    log_path = CACHE_PATH.parent / "daemon.log"
    pid_path = CACHE_PATH.parent / "daemon.pid"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if pid_path.exists():
        try:
            old = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            old = 0
        if _pid_alive(old):
            print("daemon already running (pid %d)" % old)
            print("log: %s" % log_path)
            return False

    read_fd, write_fd = os.pipe()
    first = os.fork()
    if first > 0:
        os.close(write_fd)
        child = os.read(read_fd, 64).decode().strip() or "?"
        os.close(read_fd)
        try:
            os.waitpid(first, 0)
        except OSError:
            pass
        print("daemon started (pid %s)" % child)
        print("log: %s" % log_path)
        return False

    os.close(read_fd)
    os.setsid()
    second = os.fork()
    if second > 0:
        os._exit(0)

    os.write(write_fd, b"%d\n" % os.getpid())
    os.close(write_fd)
    try:
        pid_path.write_text("%d\n" % os.getpid(), encoding="utf-8")
    except OSError:
        pass

    devnull = os.open(os.devnull, os.O_RDONLY)
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(devnull, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    if devnull > 2:
        os.close(devnull)
    if log_fd > 2:
        os.close(log_fd)
    print("daemon pid %d" % os.getpid(), flush=True)
    return True


def _is_session_error(snap: UsageSnapshot) -> bool:
    if not snap.status_line:
        return False
    return any(m in snap.status_line for m in _SESSION_ERROR_MARKERS)


def _set_token() -> int:
    """Grava o cookie de sessao no token file, com permissao 600."""
    import os
    from pathlib import Path

    from .auth import token_file_path

    if sys.stdin.isatty():
        print("Cole o valor do cookie WorkosCursorSessionToken e pressione Enter.")
        print("(Ele nao sera ecoado nem ficara no historico do shell.)")
        try:
            import getpass

            value = getpass.getpass("cookie: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 130
    else:
        value = sys.stdin.read()

    value = (value or "").strip()
    if not value:
        print("Nada foi lido do stdin.", file=sys.stderr)
        return 1

    # Aceita a linha inteira "CURSOR_SESSION_TOKEN='...'" por conveniencia.
    # So corta no '=' nesse prefixo: um JWT tem '=' de padding.
    if value.startswith("CURSOR_SESSION_TOKEN="):
        value = value.split("=", 1)[1].strip().strip("'\"")

    path = token_file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        os.chmod(path, 0o600)
    except OSError as exc:
        print("Falha ao gravar %s: %s" % (path, exc), file=sys.stderr)
        return 1

    print("Token salvo em %s (permissao 600)." % path)
    print("Validando...")
    snap, _ = _refresh(verbose=False)
    if _is_session_error(snap) or not snap.email:
        print()
        print("Ainda nao autenticou. Diagnostico:")
        return _check()
    print("OK — sessao valida para %s" % snap.email)
    return 0


def _check() -> int:
    """Explica por que a sessao nao esta sendo encontrada."""
    from .auth import SessionNotFound, describe_token_format, resolve_cookie_value, token_file_path

    print("Token file : %s" % token_file_path())
    print("  existe   : %s" % token_file_path().exists())
    print("  perms    : %s" % (
        oct(token_file_path().stat().st_mode & 0o777)
        if token_file_path().exists() else "-"
    ))
    env = __import__("os").environ.get("CURSOR_SESSION_TOKEN")
    print("Env var    : %s" % ("definida" if env else "nao definida"))
    print()
    try:
        cookie = resolve_cookie_value(verbose=True)
        print("Cookie montado com sucesso (%d chars)." % len(cookie))
        print("Testando a API...")
        snap, _ = _refresh(verbose=False)
        if snap.email:
            print("OK — autenticado como %s" % snap.email)
            return 0
        print("Falhou na API: %s" % (snap.status_line or "(sem mensagem)"))
        return 2
    except SessionNotFound as exc:
        print(str(exc))
        return 2
    except Exception as exc:
        print("Erro inesperado: %s" % exc)
        return 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="gnome-cursor-usage", description="Grok Build usage")
    p.add_argument("--fetch", action="store_true", help="call API and print summary")
    p.add_argument("--write-cache", action="store_true", help="write ~/.cache/.../status.json")
    p.add_argument(
        "--daemon",
        action="store_true",
        help="refresh cache in a loop (for GNOME extension)",
    )
    p.add_argument("--json", action="store_true", help="with --fetch, print raw JSON")
    p.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL_SEC,
        help="daemon interval in seconds (default: constants.py)",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument(
        "--set-token",
        action="store_true",
        help="save the session cookie to the token file (reads it from stdin)",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="diagnose why the session is not being found",
    )
    p.add_argument("-V", "--version", action="version", version=__version__)
    args = p.parse_args(argv)

    if args.set_token:
        return _set_token()

    if args.check:
        return _check()

    if args.daemon:
        if not _detach_daemon():
            return 0
        interval = max(60, args.interval)
        while True:
            try:
                _refresh(verbose=args.verbose)
            except Exception as exc:
                write_status_cache(
                    UsageSnapshot(status_line="Update failed: %s" % exc),
                )
            time.sleep(interval)

    if not (args.fetch or args.write_cache):
        p.print_help()
        return 0

    snap, path = _refresh(verbose=args.verbose)
    if args.write_cache and not args.fetch:
        print(path)
        if _is_session_error(snap):
            return 2
        return 0

    if args.json:
        from dataclasses import asdict

        print(json.dumps(asdict(snap), indent=2, default=str))
        return 0

    for line in snap.menu_lines() or ["(no data)"]:
        print(line)
    print("Panel label:", snap.short_label(), "|", snap.tray_title())
    print("Cache:", CACHE_PATH)
    if _is_session_error(snap):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
