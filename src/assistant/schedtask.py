"""The Windows scheduled task that starts `assistant service run` at your logon (Phase 5c).

Checked on Microsoft Learn on 2026-12-12 (Task Scheduler schema; Register-ScheduledTask;
Principal.LogonType; TaskSettings.ExecutionTimeLimit; New-ScheduledTaskSettingsSet):

- Logon type InteractiveToken: "User must already be logged on. The task will be run only in
  an existing interactive session." No password is stored. S4U was ruled out: it has "no
  access to either the network or encrypted files", so no Graph and no token cache.
- A task is stopped 72 hours after it starts unless ExecutionTimeLimit says otherwise; "A
  value of PT0S will enable the task to run indefinitely."
- MultipleInstancesPolicy IgnoreNew: a second start while it runs is ignored.
- Register-ScheduledTask -TaskName <name> -Xml <string> [-Force] registers it from XML.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from xml.sax.saxutils import escape

TASK_NAME = "Email assistant"
DESCRIPTION = (
    "Email assistant: llama-server, the poller and the review page, started at your logon "
    "(assistant service run). Logs: data\\logs."
)
POWERSHELL = "powershell.exe"

RunCommand = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class ServiceError(Exception):
    pass


def current_user() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if not user:
        raise ServiceError("USERNAME is not set; cannot tell which account the task runs as")
    return f"{domain}\\{user}" if domain else user


def windowless_python() -> Path:
    """pythonw.exe of this environment: the task runs with no console window."""
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if not candidate.exists():
        raise ServiceError(f"pythonw.exe not found next to {exe}")
    return candidate


def task_xml(*, user: str, pythonw: Path, workdir: Path) -> str:
    u, cmd, cwd = escape(user), escape(str(pythonw)), escape(str(workdir))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>{u}</Author>
    <Description>{DESCRIPTION}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{u}</UserId>
      <Delay>PT30S</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{u}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>6</Priority>
    <RestartOnFailure>
      <Interval>PT5M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{cmd}</Command>
      <Arguments>-m assistant service run</Arguments>
      <WorkingDirectory>{cwd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _powershell(script: str, run: RunCommand) -> None:
    result = run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script])
    if result.returncode != 0:
        raise ServiceError((result.stderr or result.stdout or "PowerShell failed").strip())


def default_run(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed PowerShell cmdlets, quoted arguments
        list(command), capture_output=True, text=True, check=False
    )


def install(xml_path: Path, xml: str, *, run: RunCommand = default_run) -> None:
    xml_path.parent.mkdir(parents=True, exist_ok=True)
    xml_path.write_text(xml, encoding="utf-16")
    _powershell(
        f"Register-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
        f"-Xml (Get-Content -Raw -LiteralPath {_ps_quote(str(xml_path))}) -Force | Out-Null",
        run,
    )


def uninstall(*, run: RunCommand = default_run) -> None:
    _powershell(f"Unregister-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Confirm:$false", run)


def start(*, run: RunCommand = default_run) -> None:
    _powershell(f"Start-ScheduledTask -TaskName {_ps_quote(TASK_NAME)}", run)


def stop(*, run: RunCommand = default_run) -> None:
    _powershell(f"Stop-ScheduledTask -TaskName {_ps_quote(TASK_NAME)}", run)
