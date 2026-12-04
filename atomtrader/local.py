"""Run Atom on your own Windows PC — paper trading only. Normally started by ``start_atom.bat``.

    python -m atomtrader.local            # start engine + dashboard, open the browser
    python -m atomtrader.local --no-browser --port 8080
    python -m atomtrader.local status     # is it running? last heartbeat, controls

What it does:
  * first run: creates ``.env`` (random dashboard token, local SQLite database in
    ``atom_data/``) — nothing leaves your computer
  * starts two child processes — the engine and the dashboard — with their logs in
    ``atom_data/logs/``; a crashed child is restarted with growing back-off, and the launcher
    gives up after repeated crashes instead of looping
  * opens the dashboard with the token in the URL fragment (never sent over the network)
  * Ctrl+C stops both gracefully (Ctrl+Break is used for children on Windows)

The engine itself refuses to start in any mode other than paper, and holds an OS lock so a
second engine can never run against the same database.
"""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import subprocess
import sys
import time
import urllib.request
import webbrowser
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from atomtrader.platform import IS_WINDOWS

MIN_PYTHON = (3, 12)
HOME_DIR = "atom_data"


# --------------------------------------------------------------------------- setup


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        out[key.strip()] = value
    return out


def ensure_setup(root: Path) -> dict[str, str]:
    """Create ``atom_data/`` and ``.env`` with the keys a local install needs. Existing values
    are never overwritten; missing ones are appended."""
    home = root / HOME_DIR
    (home / "logs").mkdir(parents=True, exist_ok=True)
    env_path = root / ".env"
    current = read_env_file(env_path)
    db_file = (home / "atom.db").resolve()
    wanted = {
        "ATOM_MODE": "paper",
        "ATOM_DATABASE_URL": f"sqlite+aiosqlite:///{db_file.as_posix()}",
        "ATOM_DASHBOARD_TOKEN": secrets.token_hex(24),
        "ATOM_TIMEZONE": "Europe/Madrid",
        "ATOM_LOG_JSON": "true",
    }
    missing = {k: v for k, v in wanted.items() if not current.get(k) or current[k].startswith("CHANGE_ME")}
    if missing:
        lines = [] if not env_path.exists() else [env_path.read_text(encoding="utf-8").rstrip("\n")]
        lines.append("# --- added by atomtrader.local (local PC install) ---")
        lines += [f"{k}={v}" for k, v in missing.items()]
        env_path.write_text("\n".join(lines).lstrip("\n") + "\n", encoding="utf-8")
        current = read_env_file(env_path)
    if current.get("ATOM_MODE", "paper") != "paper":
        raise SystemExit("ATOM_MODE in .env is not 'paper' - this build only supports paper trading")
    return current


# --------------------------------------------------------------------------- supervisor


@dataclass
class Child:
    name: str
    cmd: list[str]
    log_path: Path
    proc: subprocess.Popen[bytes] | None = None
    crashes: deque[float] = field(default_factory=deque)
    next_start: float = 0.0
    gave_up: bool = False


class Supervisor:
    """Keeps child processes alive; restarts crashes with back-off; stops them gracefully."""

    def __init__(self, children: list[Child], env: dict[str, str], max_crashes: int = 5,
                 crash_window_s: float = 600.0, base_backoff_s: float = 2.0, max_backoff_s: float = 300.0,
                 echo=print) -> None:  # noqa: ANN001
        self.children = children
        self.env = env
        self.max_crashes = max_crashes
        self.window = crash_window_s
        self.base = base_backoff_s
        self.max_backoff = max_backoff_s
        self.echo = echo

    def _spawn(self, c: Child) -> None:
        c.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(c.log_path, "ab")  # noqa: SIM115 - owned by the child for its lifetime
        kwargs: dict = {"stdout": log, "stderr": subprocess.STDOUT, "env": self.env}
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True  # Ctrl+C goes to the launcher, which stops children in order
        c.proc = subprocess.Popen(c.cmd, **kwargs)
        log.close()  # the child has its own handle

    def start(self) -> None:
        for c in self.children:
            self._spawn(c)
            self.echo(f"started {c.name} (pid {c.proc.pid}); log: {c.log_path}")  # type: ignore[union-attr]

    def poll_once(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for c in self.children:
            if c.gave_up:
                continue
            if c.proc is not None and c.proc.poll() is None:
                continue
            if c.proc is not None:  # just exited
                code = c.proc.returncode
                c.proc = None
                c.crashes.append(now)
                while c.crashes and now - c.crashes[0] > self.window:
                    c.crashes.popleft()
                if len(c.crashes) >= self.max_crashes:
                    c.gave_up = True
                    self.echo(f"!! {c.name} crashed {len(c.crashes)} times in {self.window / 60:.0f} min - "
                              f"not restarting. See {c.log_path}")
                    continue
                delay = min(self.max_backoff, self.base * 2 ** (len(c.crashes) - 1))
                c.next_start = now + delay
                self.echo(f"!! {c.name} exited with code {code}; restarting in {delay:.0f}s (log: {c.log_path})")
            if now >= c.next_start:
                self._spawn(c)
                self.echo(f"restarted {c.name} (pid {c.proc.pid})")  # type: ignore[union-attr]

    def alive(self) -> bool:
        return any(not c.gave_up for c in self.children)

    def stop(self, timeout_s: float = 60.0) -> None:
        # Engine first so it finishes its cycle and persists state, then the dashboard.
        for c in self.children:
            if c.proc is None or c.proc.poll() is not None:
                continue
            try:
                if IS_WINDOWS:
                    os.kill(c.proc.pid, signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
                else:
                    c.proc.send_signal(signal.SIGTERM)
            except OSError:
                pass
            try:
                c.proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                self.echo(f"{c.name} did not stop in {timeout_s:.0f}s; terminating")
                c.proc.kill()
                c.proc.wait()
            self.echo(f"stopped {c.name}")


# --------------------------------------------------------------------------- commands


def wait_for_http(url: str, timeout_s: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):  # noqa: S310 - localhost only
                return True
        except OSError:
            time.sleep(0.5)
    return False


def status(env: dict[str, str]) -> int:
    import asyncio
    from datetime import UTC, datetime

    from atomtrader.persistence.repository import Repository
    from atomtrader.persistence.trading_store import TradingStore

    async def _read() -> tuple[dict | None, dict | None]:
        repo = Repository(env["ATOM_DATABASE_URL"])
        await repo.init()
        st = TradingStore(repo.sessionmaker)
        acct, ctrl = await st.load_state("dash:account"), await st.load_state("controls:paper")
        await repo.close()
        return acct, ctrl

    acct, ctrl = asyncio.run(_read())
    if not acct:
        print("No heartbeat yet - the engine has not completed a cycle on this database.")
        return 1
    age = (datetime.now(UTC) - datetime.fromisoformat(acct["at"])).total_seconds()
    print(f"{acct.get('label', 'PAPER')} | last heartbeat {age:.0f}s ago ({'RUNNING' if age < 300 else 'NOT RUNNING / STALE'})")
    print(f"equity EUR {acct.get('equity_eur')} | cash EUR {acct.get('cash_eur')} | daily P&L EUR {acct.get('daily_pnl_eur')}")
    if ctrl:
        print(f"autonomous={ctrl.get('autonomous')} emergency_stop={ctrl.get('emergency_stop')} "
              f"paused={ctrl.get('global_pause')} paused_chains={ctrl.get('paused_chains')}")
    return 0


def _interrupt(*_a: object) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < MIN_PYTHON:
        raise SystemExit(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required (found {sys.version.split()[0]})")
    ap = argparse.ArgumentParser(prog="atomtrader.local", description="Run Atom (paper trading) on this computer")
    ap.add_argument("command", nargs="?", default="start", choices=["start", "status"])
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--autonomous", action="store_true", help="enable autonomous PAPER entries at start")
    args = ap.parse_args(argv)
    # Print each line immediately, also when the output is redirected (Task Scheduler, a log file).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)

    root = Path.cwd()
    file_env = ensure_setup(root)
    # PYTHONUNBUFFERED: children write straight to their log files, so the logs are always current.
    env = {**os.environ, **file_env, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    if args.command == "status":
        return status(env)

    home = root / HOME_DIR
    engine_cmd = [sys.executable, "-m", "atomtrader.engine.main"] + (["--autonomous"] if args.autonomous else [])
    dash_cmd = [sys.executable, "-m", "atomtrader.dashboard.app", "--host", "127.0.0.1", "--port", str(args.port)]
    if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break / closing the console -> same clean stop as Ctrl+C
        signal.signal(signal.SIGBREAK, _interrupt)
    sup = Supervisor([Child("engine", engine_cmd, home / "logs" / "engine.log"),
                      Child("dashboard", dash_cmd, home / "logs" / "dashboard.log")], env)
    print("Atom - PAPER TRADING ONLY (simulated funds). Starting...")
    sup.start()
    url = f"http://127.0.0.1:{args.port}/"
    if wait_for_http(url):
        print(f"Dashboard: {url}  (token is in .env as ATOM_DASHBOARD_TOKEN)")
        if not args.no_browser:
            webbrowser.open(f"{url}#token={file_env['ATOM_DASHBOARD_TOKEN']}")
    else:
        print(f"Dashboard did not answer on {url} - see {home / 'logs' / 'dashboard.log'}")
    print("Running. Keep this window open; press Ctrl+C to stop. Your PC must stay awake for stops to be watched.")
    try:
        while sup.alive():
            sup.poll_once()
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        sup.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
