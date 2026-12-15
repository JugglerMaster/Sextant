from __future__ import annotations

import codecs
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .config import AgentConfig

TRUNCATION_NOTE = "\n\n[output truncated by sextant-agent]"
ChunkCallback = Callable[[str, str], None]

# Service names used for the agent on each platform. A remote shell command that
# restarts/stops one of these kills the agent process itself, so it must be
# scheduled to run *after* the command result has been reported.
_AGENT_SERVICE_NAMES = ("sextant-agent", "sextant.agent", "SextantAgent")


def _is_agent_service_restart(command: str) -> bool:
    """Return True when *command* would restart/stop the agent's own service."""
    lowered = command.lower()
    if not any(name.lower() in lowered for name in _AGENT_SERVICE_NAMES):
        return False
    restart_tokens = ("restart", "stop", "reload", "kill", "end", "terminate")
    return any(tok in lowered for tok in restart_tokens)


def _schedule_agent_restart() -> None:
    """Schedule a restart of the agent service in a detached background process.

    Uses systemd-run on Linux to create a transient timer that fires after a
    short delay, so the restart survives the agent process being killed.
    On Windows, spawns a detached process that waits then restarts the task.
    """
    if os.name == "nt":
        # The initial delay gives the agent time to report the update result.
        # schtasks /End alone proved unreliable at actually terminating the
        # agent process (both 0.8.35 Windows rollouts stalled with the task
        # still registered as "running", so every follow-up /Run was refused
        # and the machine kept running the stale version with the junction
        # already switched). Follow /End with a direct Stop-Process, clear any
        # stale "currently running" task state before retrying /Run, wait for
        # the new process to actually appear, and log every step to
        # restart.log so a failure can be diagnosed after the fact.
        script = (
            "$log = Join-Path $env:ProgramData 'SextantAgent\\restart.log'\n"
            "function Log($msg) {\n"
            "  \"$(Get-Date -Format o) $msg\" | Out-File -FilePath $log -Append -Encoding utf8\n"
            "}\n"
            "Start-Sleep -Seconds 5\n"
            "Log 'restart script starting'\n"
            "schtasks /End /TN SextantAgent 2>$null\n"
            "Stop-Process -Name sextant-agent -Force -ErrorAction SilentlyContinue\n"
            "Start-Sleep -Seconds 2\n"
            "$done = $false\n"
            "for ($i = 0; $i -lt 12; $i++) {\n"
            "  $alive = Get-Process -Name sextant-agent -ErrorAction SilentlyContinue\n"
            "  if ($alive) {\n"
            "    Log \"attempt $i: agent process alive (pid $($alive.Id))\"\n"
            "    break\n"
            "  }\n"
            "  $out = (schtasks /Run /TN SextantAgent 2>&1 | Out-String).Trim()\n"
            "  Log \"attempt $i: /Run -> $out\"\n"
            "  if ($out -notmatch 'SUCCESS') {\n"
            "    # Stale 'currently running' state: try to clear it, then retry.\n"
            "    schtasks /End /TN SextantAgent 2>$null | Out-Null\n"
            "    Start-Sleep -Seconds 3\n"
            "    continue\n"
            "  }\n"
            "  # /Run accepted: wait up to 30s for the new process to appear.\n"
            "  for ($j = 0; $j -lt 6; $j++) {\n"
            "    Start-Sleep -Seconds 5\n"
            "    if (Get-Process -Name sextant-agent -ErrorAction SilentlyContinue) {\n"
            "      Log 'agent restarted successfully'\n"
            "      $done = $true\n"
            "      break\n"
            "    }\n"
            "  }\n"
            "  if ($done) { break }\n"
            "  Log 'no process after /Run SUCCESS; retrying'\n"
            "}\n"
            "if (-not $done) { Log 'restart FAILED: agent did not come back' }\n"
        )
        try:
            subprocess.Popen(
                ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=0x00000008 | 0x00000200,
                close_fds=True,
            )
        except OSError:
            pass
        return
    # Linux: use systemd-run to create a transient timer.
    try:
        subprocess.run(
            [
                "systemd-run", "--on-active=3", "--unit=sextant-agent-restart",
                "--collect", "systemctl", "restart", "sextant-agent",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        # Fallback: detached shell with a delay.
        try:
            subprocess.Popen(
                ["sh", "-c", "sleep 3; systemctl restart sextant-agent"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError:
            pass


def truncate_output(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(TRUNCATION_NOTE))] + TRUNCATION_NOTE


def _popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {"start_new_session": True}


def run_capture(
    args: list[str],
    timeout: int,
    input_text: str | None = None,
    max_output: int = 200_000,
    env: dict[str, str] | None = None,
    on_chunk: ChunkCallback | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    cap = max(1024, int(max_output))
    try:
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            **_popen_kwargs(),
        )
    except OSError as exc:
        return {
            "status": "failed",
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "error": f"Could not start process: {exc}",
        }

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    totals = {"stdout": 0, "stderr": 0}
    exceeded = threading.Event()
    lock = threading.Lock()

    def reader(stream, name: str, chunks: list[bytes]) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def emit(text: str) -> None:
            if not text or on_chunk is None:
                return
            try:
                on_chunk(name, text)
            except Exception:
                # Streaming is best-effort; the final result remains authoritative.
                pass

        while True:
            try:
                # read() waits for the full buffer size or EOF, which would
                # delay small/interactive output until the command finishes.
                # read1() returns whatever is currently available.
                read = getattr(stream, "read1", stream.read)
                data = read(8192)
            except (OSError, ValueError):
                break
            if not data:
                break
            captured = b""
            with lock:
                room = cap - totals[name]
                if room > 0:
                    captured = data[:room]
                    chunks.append(captured)
                    totals[name] += len(captured)
                if totals[name] >= cap:
                    exceeded.set()
            if captured:
                emit(decoder.decode(captured))
        emit(decoder.decode(b"", final=True))

    out_thread = threading.Thread(target=reader, args=(process.stdout, "stdout", stdout_chunks), daemon=True)
    err_thread = threading.Thread(target=reader, args=(process.stderr, "stderr", stderr_chunks), daemon=True)
    out_thread.start()
    err_thread.start()

    if input_text is not None and process.stdin is not None:
        def write_stdin() -> None:
            try:
                process.stdin.write(input_text.encode("utf-8"))
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        threading.Thread(target=write_stdin, daemon=True).start()

    timed_out = False
    output_exceeded = False
    deadline = time.monotonic() + max(1, int(timeout))
    while process.poll() is None:
        if exceeded.is_set():
            output_exceeded = True
            _kill_tree(process)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_tree(process)
            break
        time.sleep(0.05)

    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        _kill_tree(process)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    out_thread.join(timeout=5)
    err_thread.join(timeout=5)
    if exceeded.is_set():
        output_exceeded = True
    stdout = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    if output_exceeded:
        stdout = truncate_output(stdout + TRUNCATION_NOTE, cap)
        stderr = truncate_output(stderr + TRUNCATION_NOTE, cap)

    exit_code = process.returncode
    status = "succeeded" if exit_code == 0 and not timed_out and not output_exceeded else "failed"
    error = ""
    if output_exceeded:
        error = f"Command output exceeded the {cap}-byte limit and was terminated."
    elif timed_out:
        error = f"Command timed out after {timeout}s and was terminated."
    elif exit_code not in (0, None):
        error = f"Command exited with code {exit_code}."
    return {
        "status": status,
        "exit_code": exit_code,
        "stdout": truncate_output(stdout, cap),
        "stderr": truncate_output(stderr, cap),
        "error": error,
    }


def _kill_tree(process: subprocess.Popen[str]) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            process.kill()
        except OSError:
            pass


def _powershell():
    return shutil.which("powershell") or shutil.which("pwsh") or "powershell"


def _powershell_capture(
    script: str,
    timeout: int,
    max_output: int,
    on_chunk: ChunkCallback | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    prefix = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
    script = script.rstrip("\r\n") + "\n\n"
    return run_capture(
        [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "-"],
        timeout,
        input_text=prefix + script,
        max_output=max_output,
        env=env,
        on_chunk=on_chunk,
    )


def run_shell(
    shell: str,
    command: str,
    timeout: int,
    max_output: int,
    on_chunk: ChunkCallback | None = None,
) -> dict[str, Any]:
    shell = shell.lower()
    if not command.strip():
        return {"status": "failed", "exit_code": None, "stdout": "", "stderr": "", "error": "Empty command."}
    # Restarting/stopping the agent's own service from within the agent kills
    # the agent process (exit -15 / SIGTERM) and the result is never reported.
    # Schedule the restart in a detached process and return success immediately.
    if _is_agent_service_restart(command):
        _schedule_agent_restart()
        return {
            "status": "succeeded",
            "exit_code": 0,
            "stdout": "Scheduled restart of the Sextant agent service in 3 seconds.\n",
            "stderr": "",
            "error": "",
        }
    if sys.platform.startswith("win"):
        if shell == "powershell":
            return _powershell_capture(command, timeout, max_output, on_chunk)
        if shell == "cmd":
            return run_capture(
                ["cmd.exe", "/d", "/s", "/c", command], timeout, max_output=max_output, on_chunk=on_chunk
            )
        if shell == "bash":
            bash = shutil.which("bash")
            if not bash:
                return {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": "bash is not installed on this Windows host.",
                }
            return run_capture([bash, "-lc", command], timeout, max_output=max_output, on_chunk=on_chunk)
    else:
        if shell == "bash":
            bash = shutil.which("bash") or "/bin/bash"
            return run_capture([bash, "-lc", command], timeout, max_output=max_output, on_chunk=on_chunk)
        if shell == "powershell":
            pwsh = shutil.which("pwsh")
            if not pwsh:
                return {
                    "status": "failed",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "error": "PowerShell (pwsh) is not installed on this host.",
                }
            return run_capture(
                [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
                timeout,
                input_text=command,
                max_output=max_output,
                on_chunk=on_chunk,
            )
        if shell == "cmd":
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "cmd.exe is only available on Windows.",
            }
    return {
        "status": "failed",
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "error": f"Unsupported shell: {shell}",
    }


def build_power_command(action: str, delay: int, os_name: str | None = None) -> list[str]:
    target_os = os_name or ("windows" if sys.platform.startswith("win") else "linux")
    if target_os == "windows":
        if action == "cancel":
            return ["shutdown.exe", "/a"]
        flag = "/s" if action == "shutdown" else "/r"
        return ["shutdown.exe", flag, "/t", str(max(0, int(delay))), "/c", "Sextant power request"]
    shutdown = shutil.which("shutdown") or "/sbin/shutdown"
    if action == "cancel":
        return [shutdown, "-c"]
    flag = "-h" if action == "shutdown" else "-r"
    if delay <= 0:
        return [shutdown, flag, "now"]
    minutes = max(1, math.ceil(delay / 60))
    return [shutdown, flag, f"+{minutes}"]


def run_power(
    action: str,
    delay: int,
    timeout: int = 15,
    max_output: int = 200_000,
    on_chunk: ChunkCallback | None = None,
) -> dict[str, Any]:
    if action not in {"shutdown", "reboot", "cancel"}:
        return {"status": "failed", "exit_code": None, "stdout": "", "stderr": "", "error": "Invalid power action."}
    command = build_power_command(action, delay)
    result = run_capture(command, timeout, max_output=max_output, on_chunk=on_chunk)
    if result["status"] == "succeeded":
        if action == "cancel":
            result["stdout"] = (result["stdout"] + "\nScheduled power action cancelled.").strip()
        else:
            result["stdout"] = (
                result["stdout"] + f"\n{action.capitalize()} scheduled in {max(0, int(delay))} second(s)."
            ).strip()
    return result


def build_service_command(action: str, name: str, os_name: str | None = None) -> list[str] | tuple[str, str]:
    target_os = os_name or ("windows" if sys.platform.startswith("win") else "linux")
    if target_os == "windows":
        safe = name.replace("'", "''")
        scripts = {
            "start": f"Start-Service -Name '{safe}' -ErrorAction Stop",
            "stop": f"Stop-Service -Name '{safe}' -Force -ErrorAction Stop",
            "restart": f"Restart-Service -Name '{safe}' -Force -ErrorAction Stop",
            "enable": f"Set-Service -Name '{safe}' -StartupType Automatic -ErrorAction Stop",
            "disable": f"Set-Service -Name '{safe}' -StartupType Disabled -ErrorAction Stop",
            "status": f"Get-Service -Name '{safe}' | Format-List Name,DisplayName,Status,StartType",
        }
        return ("powershell", scripts[action])
    systemctl = shutil.which("systemctl") or "/bin/systemctl"
    if action == "status":
        return [systemctl, "status", "--no-pager", "--lines=10", name]
    return [systemctl, action, name]


def run_service(
    action: str,
    name: str,
    timeout: int = 60,
    max_output: int = 200_000,
    on_chunk: ChunkCallback | None = None,
) -> dict[str, Any]:
    if action not in {"start", "stop", "restart", "enable", "disable", "status"}:
        return {"status": "failed", "exit_code": None, "stdout": "", "stderr": "", "error": "Invalid service action."}
    command = build_service_command(action, name)
    if isinstance(command, tuple):
        return _powershell_capture(command[1], timeout, max_output, on_chunk)
    return run_capture(command, timeout, max_output=max_output, on_chunk=on_chunk)


def execute_command(
    command: dict[str, Any],
    config: AgentConfig,
    remote_policy: dict[str, Any] | None = None,
    on_chunk: ChunkCallback | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    policy = remote_policy if isinstance(remote_policy, dict) else {}
    allow_shell = config.allow_shell and bool(policy.get("allow_shell", True))
    allow_power = config.allow_power and bool(policy.get("allow_power", True))
    allow_service = config.allow_service and bool(policy.get("allow_service", True))
    kind = str(command.get("kind", ""))
    args = command.get("args") or {}
    if not isinstance(args, dict):
        return {"status": "failed", "exit_code": None, "stdout": "", "stderr": "", "error": "Invalid args."}
    if kind == "shell":
        if not allow_shell:
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Shell commands are disabled by local or server policy.",
            }
        return run_shell(
            str(args.get("shell", "bash")),
            str(args.get("command", "")),
            int(args.get("timeout", 60)),
            config.max_output_bytes,
            on_chunk,
        )
    if kind == "power":
        if not allow_power:
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Power commands are disabled by local or server policy.",
            }
        return run_power(
            str(args.get("action", "")),
            int(args.get("delay", 30)),
            max_output=config.max_output_bytes,
            on_chunk=on_chunk,
        )
    if kind == "service":
        if not allow_service:
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Service commands are disabled by local or server policy.",
            }
        return run_service(
            str(args.get("action", "")),
            str(args.get("name", "")),
            max_output=config.max_output_bytes,
            on_chunk=on_chunk,
        )
    if kind == "package":
        from .packages import apply_actions

        return apply_actions(args.get("actions"), config, policy)
    if kind == "managed_configs":
        from .managed_configs import apply_managed_configs

        if client is None:
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Agent client not available.",
            }
        return apply_managed_configs(config, client, args.get("configs") or [], policy)
    if kind == "domain":
        if not allow_shell:
            return {
                "status": "failed",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
                "error": "Domain commands are disabled by local or server policy.",
            }
        from .domain import run_domain

        return run_domain(
            args,
            allow_packages=config.allow_packages
            and bool(policy.get("allow_packages", True)),
            timeout=max(30, min(900, int(args.get("timeout", 300)))),
            max_output=config.max_output_bytes,
            on_chunk=on_chunk,
        )
    if kind == "refresh":
        return {
            "status": "succeeded",
            "exit_code": 0,
            "stdout": "Metrics refresh requested.",
            "stderr": "",
            "error": "",
        }
    return {"status": "failed", "exit_code": None, "stdout": "", "stderr": "", "error": "Unsupported command kind."}
