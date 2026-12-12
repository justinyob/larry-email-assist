"""Run everything unattended (Phase 5c): `assistant service run`.

The scheduled task starts this at your logon, with no console window. It starts llama-server
(when ASSISTANT_LLAMA_SERVER_COMMAND is set and it is not already running), waits for it to
answer, then starts `assistant -v run` and `assistant web`, and restarts any of them that
exits, waiting longer after each quick crash (2 s, 4 s, ... up to 15 min). A child that ran for
10 minutes counts as healthy again.

Each child's output goes to its own file under data/logs/ (llama-server.log, runner.log,
web.log; the supervisor's own lines in service.log), rotated at 5 MB with 5 old files kept.
The supervisor is the only writer of each file, so rotation never fights a Windows file lock.
The runner logs at INFO, which carries ids, counts and error types, never mail text
(tests/test_log_hygiene.py).

On Windows every child is put in a kill-on-close job (winjob.py), so ending the scheduled task
ends all of them, with nothing left orphaned.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Protocol

log = logging.getLogger(__name__)

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 5
BACKOFF_FIRST_S = 2.0
BACKOFF_MAX_S = 15 * 60.0
HEALTHY_AFTER_S = 10 * 60.0
LLAMA_WAIT_S = 300.0
STOP_GRACE_S = 10.0
TICK_S = 1.0


class Job(Protocol):
    def add(self, proc: subprocess.Popen[str]) -> None: ...
    def close(self) -> None: ...


Spawn = Callable[[str | Sequence[str]], subprocess.Popen[str]]


@dataclass(frozen=True, slots=True)
class ChildSpec:
    name: str  # also the log file name
    command: str | Sequence[str]  # a string is passed to CreateProcess as-is (Windows)


@dataclass(slots=True)
class _Child:
    spec: ChildSpec
    logger: logging.Logger
    proc: subprocess.Popen[str] | None = None
    started_at: float = 0.0
    failures: int = 0
    next_start: float = 0.0
    pump: threading.Thread | None = field(default=None, repr=False)


def rotating_logger(logs_dir: Path, name: str) -> logging.Logger:
    """A logger that writes only to data/logs/<name>.log, rotated."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"assistant.service.child.{name}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for old in list(logger.handlers):
        logger.removeHandler(old)
        old.close()
    handler = RotatingFileHandler(
        logs_dir / f"{name}.log",
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUPS,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    return logger


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"  # lines reach the log as they are written
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def default_spawn(command: str | Sequence[str]) -> subprocess.Popen[str]:
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    return subprocess.Popen(  # noqa: S603 - our own commands, from settings, no shell
        command if isinstance(command, str) else list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=child_env(),
        creationflags=flags,
    )


def console_python() -> str:
    """python.exe next to the running interpreter (the service itself runs as pythonw.exe)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (console := exe.with_name("python.exe")).exists():
        return str(console)
    return str(exe)


def assistant_children(python: str | None = None) -> list[ChildSpec]:
    py = python or console_python()
    return [
        ChildSpec("runner", [py, "-m", "assistant", "-v", "run"]),
        ChildSpec("web", [py, "-m", "assistant", "web"]),
    ]


def _pump(stream: IO[str], logger: logging.Logger) -> None:
    for line in stream:
        logger.info(line.rstrip("\r\n"))


class Supervisor:
    def __init__(
        self,
        children: Sequence[ChildSpec],
        logs_dir: Path,
        *,
        llama: ChildSpec | None = None,
        llama_healthy: Callable[[], bool] = lambda: True,
        spawn: Spawn = default_spawn,
        job: Job | None = None,
        clock: Callable[[], float] = time.monotonic,
        llama_wait_s: float = LLAMA_WAIT_S,
        tick_s: float = TICK_S,
    ) -> None:
        self._logs_dir = logs_dir
        self._llama_spec = llama
        self._llama_healthy = llama_healthy
        self._spawn = spawn
        self._job = job
        self._clock = clock
        self._llama_wait_s = llama_wait_s
        self._tick_s = tick_s
        self._children = [_Child(spec, rotating_logger(logs_dir, spec.name)) for spec in children]
        self._llama: _Child | None = None
        self.starts: dict[str, int] = {}

    # -- lifecycle ---------------------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        log.info("service starting")
        try:
            self._start_llama(stop)
            for child in self._children:
                if stop.is_set():
                    break
                self._start(child)
            while not stop.wait(self._tick_s):
                self.check()
        finally:
            self.shutdown()
            log.info("service stopped")

    def _start_llama(self, stop: threading.Event) -> None:
        if self._llama_spec is None:
            log.info("llama-server: not managed (ASSISTANT_LLAMA_SERVER_COMMAND is empty)")
            return
        if self._llama_healthy():
            log.info("llama-server: already running; not managed by the service")
            return
        self._llama = _Child(self._llama_spec, rotating_logger(self._logs_dir, "llama-server"))
        self._start(self._llama)
        deadline = self._clock() + self._llama_wait_s
        while not stop.is_set() and self._clock() < deadline:
            if self._llama_healthy():
                log.info("llama-server: ready")
                return
            if stop.wait(min(2.0, self._tick_s * 2)):
                return
        log.warning(
            "llama-server: not ready after %.0f s; starting the rest anyway", self._llama_wait_s
        )

    def _all(self) -> list[_Child]:
        return ([self._llama] if self._llama is not None else []) + self._children

    def _start(self, child: _Child) -> None:
        try:
            proc = self._spawn(child.spec.command)
        except OSError as exc:
            log.error("%s: could not start (%s)", child.spec.name, type(exc).__name__)
            self._schedule_restart(child, ran_for=0.0)
            return
        if self._job is not None:
            try:
                self._job.add(proc)
            except OSError as exc:
                log.warning("%s: not added to the job (%s)", child.spec.name, type(exc).__name__)
        child.proc = proc
        child.started_at = self._clock()
        self.starts[child.spec.name] = self.starts.get(child.spec.name, 0) + 1
        if proc.stdout is not None:
            child.pump = threading.Thread(
                target=_pump, args=(proc.stdout, child.logger), daemon=True
            )
            child.pump.start()
        log.info("%s: started (pid %d)", child.spec.name, proc.pid)

    def _schedule_restart(self, child: _Child, *, ran_for: float) -> None:
        if ran_for >= HEALTHY_AFTER_S:
            child.failures = 0
        wait = min(BACKOFF_FIRST_S * (2**child.failures), BACKOFF_MAX_S)
        child.failures += 1
        child.next_start = self._clock() + wait
        log.warning("%s: restarting in %.0f s", child.spec.name, wait)

    def check(self) -> None:
        """One supervision step: note exits, restart what is due."""
        now = self._clock()
        for child in self._all():
            if child.proc is not None:
                code = child.proc.poll()
                if code is None:
                    continue
                if child.pump is not None:
                    child.pump.join(timeout=2.0)
                log.warning("%s: exited with code %d", child.spec.name, code)
                child.proc = None
                self._schedule_restart(child, ran_for=now - child.started_at)
            elif now >= child.next_start:
                self._start(child)

    def shutdown(self) -> None:
        running = [c for c in reversed(self._all()) if c.proc is not None]
        for child in running:
            assert child.proc is not None  # noqa: S101
            child.proc.terminate()
        deadline = time.monotonic() + STOP_GRACE_S
        for child in running:
            assert child.proc is not None  # noqa: S101
            try:
                child.proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.proc.kill()
                child.proc.wait()
            child.proc = None
        if self._job is not None:
            self._job.close()

    def running(self) -> dict[str, bool]:
        return {c.spec.name: c.proc is not None and c.proc.poll() is None for c in self._all()}


def configure_service_logging(logs_dir: Path) -> None:
    """The supervisor's own lines go to data/logs/service.log (no console under pythonw)."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        logs_dir / "service.log",
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUPS,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.setLevel(logging.INFO)
    log.propagate = False
    log.addHandler(handler)
