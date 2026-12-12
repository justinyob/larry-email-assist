"""Phase 5c: the supervisor, the scheduled task definition and the kill-on-close job."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError

from assistant import schedtask
from assistant.config import Settings
from assistant.service import ChildSpec, Supervisor, assistant_children, default_spawn

PY = sys.executable
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


def py(code: str) -> list[str]:
    return [PY, "-c", code]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def wait_exit(sup: Supervisor, name: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while sup.running().get(name) and time.monotonic() < deadline:
        time.sleep(0.05)


# -- supervisor ----------------------------------------------------------------------------------


def test_child_output_goes_to_its_own_log_and_a_crash_restarts_with_backoff(
    tmp_path: Path,
) -> None:
    clock = Clock()
    sup = Supervisor(
        [ChildSpec("runner", py("print('cycle line'); raise SystemExit(3)"))],
        tmp_path,
        clock=clock,
    )
    sup._start(sup._children[0])
    wait_exit(sup, "runner")
    sup.check()  # notes the exit, schedules a restart in 2 s
    assert sup.starts == {"runner": 1}
    sup.check()
    assert sup.starts == {"runner": 1}  # not yet
    clock.now += 2.0
    sup.check()
    assert sup.starts == {"runner": 2}
    wait_exit(sup, "runner")
    sup.check()  # second quick crash: 4 s
    clock.now += 3.0
    sup.check()
    assert sup.starts == {"runner": 2}
    clock.now += 1.0
    sup.check()
    assert sup.starts == {"runner": 3}
    sup.shutdown()
    text = (tmp_path / "runner.log").read_text(encoding="utf-8")
    assert text.count("cycle line") >= 2


def test_a_child_that_ran_ten_minutes_restarts_quickly_again(tmp_path: Path) -> None:
    clock = Clock()
    sup = Supervisor([ChildSpec("web", py("raise SystemExit(1)"))], tmp_path, clock=clock)
    child = sup._children[0]
    child.failures = 6  # several crashes earlier
    sup._start(child)
    clock.now += 601.0
    wait_exit(sup, "web")
    sup.check()
    assert child.failures == 1 and child.next_start == clock.now + 2.0
    sup.shutdown()


def test_llama_server_is_started_first_and_waited_for(tmp_path: Path) -> None:
    started: list[str] = []
    healthy = [False]

    def spawn(command: str | Sequence[str]) -> subprocess.Popen[str]:
        name = "llama" if "llama" in str(command) else "other"
        started.append(name)
        if name == "llama":
            healthy[0] = True
        return default_spawn(py("import time; time.sleep(30)"))

    sup = Supervisor(
        [ChildSpec("runner", ["runner"]), ChildSpec("web", ["web"])],
        tmp_path,
        llama=ChildSpec("llama-server", "llama-server.exe -m model.gguf"),
        llama_healthy=lambda: healthy[0],
        spawn=spawn,
        tick_s=0.01,
    )
    stop = threading.Event()
    thread = threading.Thread(target=sup.run, args=(stop,))
    thread.start()
    deadline = time.monotonic() + 10
    while len(started) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert started == ["llama", "other", "other"]
    assert sup.running() == {"llama-server": True, "runner": True, "web": True}
    stop.set()
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert not any(sup.running().values())  # stopping stops every child


def test_llama_server_already_running_is_left_alone(tmp_path: Path) -> None:
    started: list[str] = []

    def spawn(command: str | Sequence[str]) -> subprocess.Popen[str]:
        started.append(str(command))
        return default_spawn(py("import time; time.sleep(30)"))

    sup = Supervisor(
        [ChildSpec("runner", ["runner"])],
        tmp_path,
        llama=ChildSpec("llama-server", "llama-server.exe"),
        llama_healthy=lambda: True,
        spawn=spawn,
        tick_s=0.01,
    )
    stop = threading.Event()
    thread = threading.Thread(target=sup.run, args=(stop,))
    thread.start()
    time.sleep(0.3)
    stop.set()
    thread.join(timeout=20)
    assert started == ["['runner']"]


def test_children_run_the_assistant_module_with_info_logging() -> None:
    runner_, web = assistant_children("python.exe")
    assert runner_.command == ["python.exe", "-m", "assistant", "-v", "run"]
    assert web.command == ["python.exe", "-m", "assistant", "web"]


def test_module_entry_point_runs_the_cli() -> None:
    out = subprocess.run(  # noqa: S603
        [PY, "-m", "assistant", "--help"], capture_output=True, text=True, check=True
    )
    assert "pause" in out.stdout and "service" in out.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_closing_the_job_ends_its_processes() -> None:
    from assistant.winjob import KillOnCloseJob

    job = KillOnCloseJob()
    proc = default_spawn(py("import time; time.sleep(60)"))
    job.add(proc)
    assert proc.poll() is None
    job.close()  # what Windows does when the supervisor process ends
    assert proc.wait(timeout=10) is not None


# -- settings ------------------------------------------------------------------------------------


def test_llama_server_command_must_bind_loopback() -> None:
    ok = Settings(llama_server_command="llama-server.exe -m m.gguf --host 127.0.0.1 --port 8080")
    assert ok.llama_server_command.startswith("llama-server.exe")
    with pytest.raises(ValidationError, match=r"127\.0\.0\.1"):
        Settings(llama_server_command="llama-server.exe --host 0.0.0.0 --port 8080")
    with pytest.raises(ValidationError):
        Settings(llama_server_command='llama-server.exe --host="192.168.1.5"')


# -- scheduled task ------------------------------------------------------------------------------


def parse(xml: str) -> ET.Element:
    return ET.fromstring(xml.split("?>", 1)[1])  # noqa: S314 - our own string


def test_task_runs_at_your_logon_as_you_forever_and_once() -> None:
    xml = schedtask.task_xml(
        user="CONTOSO\\jordan",
        pythonw=Path("C:/work/assistant/.venv/Scripts/pythonw.exe"),
        workdir=Path("C:/work/a & b"),
    )
    root = parse(xml)
    assert root.findtext("t:Triggers/t:LogonTrigger/t:UserId", namespaces=NS) == "CONTOSO\\jordan"
    principal = root.find("t:Principals/t:Principal", NS)
    assert principal is not None
    assert principal.findtext("t:LogonType", namespaces=NS) == "InteractiveToken"
    assert principal.findtext("t:RunLevel", namespaces=NS) == "LeastPrivilege"
    settings = root.find("t:Settings", NS)
    assert settings is not None
    assert settings.findtext("t:ExecutionTimeLimit", namespaces=NS) == "PT0S"  # not 72 h
    assert settings.findtext("t:MultipleInstancesPolicy", namespaces=NS) == "IgnoreNew"
    assert settings.findtext("t:DisallowStartIfOnBatteries", namespaces=NS) == "false"
    exec_ = root.find("t:Actions/t:Exec", NS)
    assert exec_ is not None
    assert exec_.findtext("t:Command", namespaces=NS).endswith("pythonw.exe")  # type: ignore[union-attr]
    assert exec_.findtext("t:Arguments", namespaces=NS) == "-m assistant service run"
    assert exec_.findtext("t:WorkingDirectory", namespaces=NS) == str(Path("C:/work/a & b"))
    assert "<Password>" not in xml


def test_install_registers_the_xml_and_uninstall_removes_it(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, "", "")

    path = tmp_path / "it's" / "service-task.xml"
    schedtask.install(path, "<?xml?><Task/>", run=run)
    assert path.read_bytes().startswith(b"\xff\xfe")  # UTF-16 with BOM, as declared
    (cmd,) = calls
    assert cmd[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    assert cmd[4].startswith("Register-ScheduledTask -TaskName 'Email assistant' -Xml ")
    assert "it''s" in cmd[4]  # quoted for PowerShell
    schedtask.uninstall(run=run)
    assert calls[1][4] == "Unregister-ScheduledTask -TaskName 'Email assistant' -Confirm:$false"


def test_powershell_failure_is_reported() -> None:
    def run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "Access is denied.")

    with pytest.raises(schedtask.ServiceError, match="Access is denied"):
        schedtask.stop(run=run)
