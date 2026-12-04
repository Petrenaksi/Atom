"""Running on a personal Windows PC. (Also run on Linux in development; CI runs them on Windows.)"""

from __future__ import annotations

import asyncio
import io
import signal
import subprocess
import sys
import textwrap
import time
from datetime import timedelta
from pathlib import Path

import pytest

from atomtrader.local import Child, Supervisor, ensure_setup, read_env_file
from atomtrader.platform import AlreadyRunning, SingleInstanceLock, install_stop_handlers, sqlite_path

PY = sys.executable
ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- shutdown handling


def test_stop_handlers_fall_back_when_loop_signals_are_unsupported(monkeypatch) -> None:
    """Windows' event loop has no add_signal_handler; Ctrl+C must still stop the engine."""
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()
    previous = signal.getsignal(signal.SIGINT)

    def unsupported(*a, **k):
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_signal_handler", unsupported)
    try:
        hooked = install_stop_handlers(loop, stop)
        assert "SIGINT" in hooked
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)  # simulate Ctrl+C
        loop.run_until_complete(asyncio.sleep(0))
        assert stop.is_set()
    finally:
        signal.signal(signal.SIGINT, previous)
        for name in ("SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is not None:
                signal.signal(sig, signal.SIG_DFL)
        loop.close()


# --------------------------------------------------------------------------- single engine per database


def test_engine_lock_is_exclusive_across_processes(tmp_path) -> None:
    lock = tmp_path / "atom.db.engine.lock"
    holder = subprocess.Popen([PY, "-c", textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from atomtrader.platform import SingleInstanceLock
        held = SingleInstanceLock(__import__('pathlib').Path({str(lock)!r})).acquire()  # keep a reference
        print('locked', flush=True)
        time.sleep(30)
    """)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(AlreadyRunning):
            SingleInstanceLock(lock).acquire()
    finally:
        holder.kill()
        holder.wait()
        holder.stdout.close()
    with SingleInstanceLock(lock):  # released by the OS when the holder died
        pass


def test_sqlite_path_parsing(tmp_path) -> None:
    assert sqlite_path(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/a.db") == (tmp_path / "a.db").resolve()
    assert sqlite_path("sqlite+aiosqlite:///:memory:") is None
    assert sqlite_path("postgresql+asyncpg://u:p@h/db") is None


# --------------------------------------------------------------------------- SQLite shared by two processes


async def test_sqlite_uses_wal_and_busy_timeout(tmp_path) -> None:
    from sqlalchemy import text

    from atomtrader.persistence.repository import Repository

    repo = Repository(f"sqlite+aiosqlite:///{(tmp_path / 'sub' / 'atom.db').as_posix()}")  # parent auto-created
    await repo.init()
    async with repo.engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA busy_timeout"))).scalar() == 15000
    await repo.close()


def test_two_processes_write_the_same_database_without_lock_errors(tmp_path) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'shared.db').as_posix()}"
    script = textwrap.dedent(f"""
        import asyncio, sys
        sys.path.insert(0, {str(ROOT)!r})
        from datetime import UTC, datetime
        from atomtrader.persistence.repository import Repository
        from atomtrader.persistence.trading_store import TradingStore, enqueue_command
        async def main(tag):
            repo = Repository({url!r}); await repo.init(); st = TradingStore(repo.sessionmaker)
            for i in range(60):
                await enqueue_command(st, "pause", {{"i": i}}, tag, datetime.now(UTC))
                await st.save_state("k:" + tag, {{"i": i}}, datetime.now(UTC))
            await repo.close()
        asyncio.run(main(sys.argv[1]))
    """)
    procs = [subprocess.Popen([PY, "-c", script, tag], stderr=subprocess.PIPE, text=True) for tag in ("engine", "dashboard")]
    errs = [p.communicate(timeout=120)[1] for p in procs]
    assert all(p.returncode == 0 for p in procs), errs

    async def count() -> int:
        from sqlalchemy import func, select

        from atomtrader.persistence.repository import Repository
        from atomtrader.persistence.trading_store import CommandRow

        repo = Repository(url)
        async with repo.sessionmaker() as s:
            n = (await s.execute(select(func.count()).select_from(CommandRow))).scalar()
        await repo.close()
        return n

    assert asyncio.run(count()) == 120


# --------------------------------------------------------------------------- first-run setup


def test_first_run_creates_env_and_keeps_existing_values(tmp_path) -> None:
    env = ensure_setup(tmp_path)
    assert len(env["ATOM_DASHBOARD_TOKEN"]) == 48 and env["ATOM_MODE"] == "paper"
    assert env["ATOM_DATABASE_URL"].startswith("sqlite+aiosqlite:///") and "atom_data" in env["ATOM_DATABASE_URL"]
    assert (tmp_path / "atom_data" / "logs").is_dir()
    token = env["ATOM_DASHBOARD_TOKEN"]
    again = ensure_setup(tmp_path)  # idempotent: the token is not regenerated
    assert again["ATOM_DASHBOARD_TOKEN"] == token


def test_setup_fills_placeholders_and_refuses_live(tmp_path) -> None:
    (tmp_path / ".env").write_text("ATOM_DASHBOARD_TOKEN=CHANGE_ME_TO_A_LONG_RANDOM_STRING\nATOM_TIMEZONE=Europe/Paris  # mine\n")
    env = ensure_setup(tmp_path)
    assert not env["ATOM_DASHBOARD_TOKEN"].startswith("CHANGE_ME") and env["ATOM_TIMEZONE"] == "Europe/Paris"
    (tmp_path / ".env").write_text("ATOM_MODE=live\n")
    with pytest.raises(SystemExit):
        ensure_setup(tmp_path)


def test_env_file_parsing(tmp_path) -> None:
    p = tmp_path / ".env"
    p.write_text('# comment\nA=1\nB="two"  # note\n\nC = three\nnot a line\n')
    assert read_env_file(p) == {"A": "1", "B": "two", "C": "three"}


# --------------------------------------------------------------------------- supervisor


def _quiet(*_a) -> None:
    pass


def test_supervisor_restarts_crashes_with_backoff_then_gives_up(tmp_path) -> None:
    import os

    c = Child("engine", [PY, "-c", "import sys; sys.exit(3)"], tmp_path / "engine.log")
    sup = Supervisor([c], dict(os.environ), max_crashes=3, base_backoff_s=10, echo=_quiet)
    sup.start()
    now = 1000.0
    c.proc.wait()
    sup.poll_once(now)  # crash 1 -> backoff 10s
    assert c.proc is None and c.next_start == now + 10
    sup.poll_once(now + 10)  # restarted
    c.proc.wait()
    sup.poll_once(now + 11)  # crash 2 -> backoff 20s
    assert c.next_start == now + 31
    sup.poll_once(now + 31)
    c.proc.wait()
    sup.poll_once(now + 32)  # crash 3 -> give up
    assert c.gave_up and not sup.alive()


def test_supervisor_stops_children_gracefully(tmp_path) -> None:
    import os

    c = Child("dashboard", [PY, "-c", "import time; time.sleep(60)"], tmp_path / "d.log")
    sup = Supervisor([c], dict(os.environ), echo=_quiet)
    sup.start()
    t0 = time.monotonic()
    sup.stop(timeout_s=10)
    assert c.proc.poll() is not None and time.monotonic() - t0 < 10


# --------------------------------------------------------------------------- console & time zones


def test_console_survives_unicode_on_legacy_code_page(monkeypatch) -> None:
    from atomtrader.logging import _safe_console

    raw = io.BytesIO()
    legacy = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", legacy)
    _safe_console()
    print("雪球2027 — United Stat es Oi l")  # would raise UnicodeEncodeError without the fix
    legacy.flush()
    assert b"\\u96ea" in raw.getvalue()
    monkeypatch.undo()
    legacy.close()


def test_time_zone_data_available() -> None:
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    madrid = datetime(2026, 7, 1, 12, 0, tzinfo=UTC).astimezone(ZoneInfo("Europe/Madrid"))
    assert madrid.utcoffset() == timedelta(hours=2)  # CEST — needs a tz database (tzdata on Windows)


# --------------------------------------------------------------------------- downtime after sleep / shutdown


async def test_engine_reports_downtime_after_pc_was_off(tmp_path, fx) -> None:
    from tests.conftest import FakeClock, StaticQuotes
    from tests.test_engine import build
    from tests.test_strategy import T0

    db = f"sqlite+aiosqlite:///{(tmp_path / 'e.db').as_posix()}"
    clock = FakeClock(T0 + timedelta(hours=2))
    eng, _ = await build(db, clock, StaticQuotes(), fx)
    await eng.store.save_state("dash:account", {"at": clock().isoformat()}, clock())
    await eng.session.repo.close()
    clock.advance(hours=7)  # laptop closed overnight
    eng2, _ = await build(db, clock, StaticQuotes(), fx)
    events = await eng2.session.repo.events("downtime")
    assert events and "420 min" in events[0].detail
    await eng2.session.repo.close()


# --------------------------------------------------------------------------- closing the window stops promptly


async def test_stop_abandons_a_slow_scan_but_never_an_entry(tmp_path, fx) -> None:
    from tests.conftest import FakeClock, StaticQuotes
    from tests.test_engine import build
    from tests.test_strategy import T0

    db = f"sqlite+aiosqlite:///{(tmp_path / 's.db').as_posix()}"
    eng, _ = await build(db, FakeClock(T0 + timedelta(hours=2)), StaticQuotes(), fx)

    async def slow_ingestion() -> None:  # rate-limited providers: a scan can take minutes
        await asyncio.sleep(3600)

    considered: list[object] = []

    async def consider(pre) -> None:  # noqa: ANN001
        considered.append(pre)

    eng.ingestion.run_once = slow_ingestion
    eng._consider = consider
    stop = asyncio.Event()
    task = asyncio.create_task(eng.run(stop))
    await asyncio.sleep(0.2)
    t0 = time.monotonic()
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert time.monotonic() - t0 < 2 and not considered
    events = [e.kind for e in await eng.session.repo.events()]
    assert "notify:system_error" not in events  # abandoning a read-only phase is not an error
    await eng.session.repo.close()
