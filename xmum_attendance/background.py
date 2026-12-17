"""Cross-platform background watcher registration (macOS LaunchAgent & Windows HKCU Run)."""
from __future__ import annotations

import base64
import datetime as _dt
import html
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

MAC_LAUNCH_AGENT_LABEL = "com.xmum.attendance.watch"
WIN_RUN_REG_NAME = "XMUM-Attendance-Watch"
WIN_TASK_NAME = "XMUM-Attendance-Wake"
_WIN_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def default_pid_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "watch.pid"
    return Path.home() / ".xmum-attendance-watch.pid"


def default_launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MAC_LAUNCH_AGENT_LABEL}.plist"


def default_watch_log_path(platform: Optional[str] = None) -> Path:
    plat = platform or sys.platform
    if plat == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XMUM-Attendance" / "watch.log"
    return Path.home() / "Library" / "Logs" / "xmum-attendance-watch.log"


def build_watch_command(
    executable: Optional[str] = None,
    frozen: Optional[bool] = None,
    app_entry_path: Optional[Path] = None,
) -> List[str]:
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    exe = str(executable or sys.executable)
    if is_frozen:
        return [exe, "--watch"]
    entry = app_entry_path or (Path(__file__).resolve().parent.parent / "app_entry.py")
    return [exe, str(entry), "--watch"]


def _calendar_xml(wake_at: Optional[_dt.datetime]) -> str:
    """Daily 06:00 refresh plus an optional one-shot wake (launchd runs missed ones after sleep)."""
    def entry(d: Dict[str, int]) -> str:
        inner = "".join(f"            <key>{k}</key><integer>{v}</integer>\n" for k, v in d.items())
        return f"        <dict>\n{inner}        </dict>\n"

    items = [entry({"Hour": 6, "Minute": 0})]
    if wake_at is not None:
        items.append(entry({"Month": wake_at.month, "Day": wake_at.day, "Hour": wake_at.hour, "Minute": wake_at.minute}))
    return "    <key>StartCalendarInterval</key>\n    <array>\n" + "".join(items) + "    </array>\n"


def build_macos_plist(
    cmd: List[str],
    log_path: Path,
    wake_at: Optional[_dt.datetime] = None,
    *,
    run_at_load: bool = True,
) -> str:
    args_xml = "\n".join(f"        <string>{html.escape(str(part))}</string>" for part in cmd)
    log_escaped = html.escape(str(log_path))
    run_at_load_tag = "<true/>" if run_at_load else "<false/>"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>Label</key>\n"
        f"    <string>{MAC_LAUNCH_AGENT_LABEL}</string>\n"
        "    <key>ProgramArguments</key>\n"
        "    <array>\n"
        f"{args_xml}\n"
        "    </array>\n"
        "    <key>RunAtLoad</key>\n"
        f"    {run_at_load_tag}\n"
        "    <key>KeepAlive</key>\n"
        "    <dict>\n"
        "        <key>SuccessfulExit</key>\n"
        "        <false/>\n"
        "    </dict>\n"
        "    <key>ThrottleInterval</key>\n"
        "    <integer>60</integer>\n"
        f"{_calendar_xml(wake_at)}"
        "    <key>ProcessType</key>\n"
        "    <string>Background</string>\n"
        "    <key>AbandonProcessGroup</key>\n"
        "    <true/>\n"
        "    <key>StandardOutPath</key>\n"
        f"    <string>{log_escaped}</string>\n"
        "    <key>StandardErrorPath</key>\n"
        f"    <string>{log_escaped}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def _clean_relaunch_env() -> Dict[str, str]:
    """Strip PyInstaller bootstrap vars so child EXEs extract cleanly after parent exits."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("_PYI_") and not k.startswith("_MEIPASS")
    }
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            open_proc = kernel32.OpenProcess
            open_proc.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            open_proc.restype = ctypes.c_void_p
            get_exit = kernel32.GetExitCodeProcess
            get_exit.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            get_exit.restype = ctypes.c_int
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            close_handle.restype = ctypes.c_int

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = open_proc(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_uint32(0)
                if not get_exit(handle, ctypes.byref(code)):
                    return False
                return code.value == STILL_ACTIVE
            finally:
                close_handle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def acquire_watch_lock(pid_path: Optional[Path] = None, *, platform: Optional[str] = None) -> bool:
    target = pid_path or default_pid_path(platform=platform)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        try:
            old_pid = int(target.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _is_pid_alive(old_pid):
                return False
        except Exception:
            pass
    target.write_text(str(os.getpid()), encoding="utf-8")
    return True


def release_watch_lock(pid_path: Optional[Path] = None, *, platform: Optional[str] = None) -> None:
    target = pid_path or default_pid_path(platform=platform)
    try:
        if target.is_file() and target.read_text(encoding="utf-8").strip() == str(os.getpid()):
            target.unlink()
    except Exception:
        pass


def _default_run(cmd: List[str]) -> tuple[int, str, str]:
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10}
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(cmd, **kwargs)
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


def is_background_watch_installed(
    *,
    platform: Optional[str] = None,
    plist_path: Optional[Path] = None,
) -> bool:
    plat = platform or sys.platform
    if plat == "darwin":
        return (plist_path or default_launch_agent_path()).is_file()
    if plat == "win32":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, WIN_RUN_REG_NAME)
                return bool(val)
        except Exception:
            return False
    return False


def enable_background_watch(
    *,
    platform: Optional[str] = None,
    plist_path: Optional[Path] = None,
    pid_path: Optional[Path] = None,
    cmd: Optional[List[str]] = None,
    run_fn: Optional[Callable[[List[str]], Any]] = None,
) -> Dict[str, Any]:
    """Install OS background watcher so notifications fire even after closing the window."""
    plat = platform or sys.platform
    watch_cmd = cmd or build_watch_command()
    runner = run_fn or _default_run

    if plat == "darwin":
        target = plist_path or default_launch_agent_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        log_path = default_watch_log_path(platform="darwin")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(build_macos_plist(watch_cmd, log_path), encoding="utf-8")

        domain = f"gui/{getattr(os, 'getuid', lambda: 0)()}" if hasattr(os, "getuid") else "gui/501"
        runner(["launchctl", "bootout", f"{domain}/{MAC_LAUNCH_AGENT_LABEL}"])
        rc, _, _ = runner(["launchctl", "bootstrap", domain, str(target)])
        if rc != 0:
            runner(["launchctl", "load", "-w", str(target)])
        return {"enabled": True, "platform": "darwin", "plist": str(target)}

    if plat == "win32":
        try:
            import winreg  # type: ignore

            reg_cmd = subprocess.list2cmdline(watch_cmd)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY) as key:
                winreg.SetValueEx(key, WIN_RUN_REG_NAME, 0, winreg.REG_SZ, reg_cmd)
        except Exception:
            pass

        lock_file = pid_path or default_pid_path(platform="win32")
        already_alive = False
        if lock_file.is_file():
            try:
                already_alive = _is_pid_alive(int(lock_file.read_text(encoding="utf-8").strip()))
            except Exception:
                already_alive = False

        if not already_alive:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            subprocess.Popen(watch_cmd, creationflags=flags, env=_clean_relaunch_env())
        return {"enabled": True, "platform": "win32"}

    return {"enabled": False, "reason": "unsupported_os"}


def disable_background_watch(
    *,
    platform: Optional[str] = None,
    plist_path: Optional[Path] = None,
    pid_path: Optional[Path] = None,
    run_fn: Optional[Callable[[List[str]], Any]] = None,
) -> Dict[str, Any]:
    """Stop and unregister the OS background watcher."""
    plat = platform or sys.platform
    runner = run_fn or _default_run

    if plat == "darwin":
        target = plist_path or default_launch_agent_path()
        domain = f"gui/{getattr(os, 'getuid', lambda: 0)()}" if hasattr(os, "getuid") else "gui/501"
        runner(["launchctl", "bootout", f"{domain}/{MAC_LAUNCH_AGENT_LABEL}"])
        if target.is_file():
            runner(["launchctl", "unload", "-w", str(target)])
            try:
                target.unlink()
            except Exception:
                pass
        return {"enabled": False, "platform": "darwin"}

    if plat == "win32":
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, WIN_RUN_REG_NAME)
        except Exception:
            pass

        try:
            runner(["powershell", "-NoProfile", "-Command",
                    f"Unregister-ScheduledTask -TaskName '{WIN_TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue"])
        except Exception:
            pass

        lock_file = pid_path or default_pid_path(platform="win32")
        if lock_file.is_file():
            try:
                pid = int(lock_file.read_text(encoding="utf-8").strip())
                if pid != os.getpid() and _is_pid_alive(pid):
                    os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
            try:
                lock_file.unlink()
            except Exception:
                pass
        return {"enabled": False, "platform": "win32"}

    return {"enabled": False}


def schedule_next_wake(
    wake_epoch: Optional[float],
    *,
    cmd: Optional[List[str]] = None,
    platform: Optional[str] = None,
    plist_path: Optional[Path] = None,
    lead_seconds: int = 0,
) -> bool:
    """Ask the OS to start the runner at ``wake_epoch`` (None = only the daily 06:00 start).

    macOS: rewrites the LaunchAgent calendar and reloads it from a detached shell (so this process
    may exit first). Windows: registers a Task Scheduler task (wake-to-run, start-when-available).
    Returns True if a change was applied.
    """
    plat = platform or sys.platform
    watch_cmd = cmd or build_watch_command()
    wake_at = _dt.datetime.fromtimestamp(wake_epoch - lead_seconds) if wake_epoch else None

    if plat == "darwin":
        target = plist_path or default_launch_agent_path()
        if not target.is_file():
            return False
        log_path = default_watch_log_path(platform="darwin")
        imminent = bool(wake_at is not None and (wake_at - _dt.datetime.now()).total_seconds() <= 90.0)
        new_xml = build_macos_plist(watch_cmd, log_path, wake_at, run_at_load=imminent)
        try:
            if target.read_text(encoding="utf-8") == new_xml:
                return False  # unchanged -> no reload, prevents RunAtLoad restart loops
            target.write_text(new_xml, encoding="utf-8")
        except Exception:
            return False
        domain = f"gui/{getattr(os, 'getuid', lambda: 0)()}"
        q_target = shlex.quote(str(target))
        script = (
            f"sleep 1; launchctl bootout {domain}/{MAC_LAUNCH_AGENT_LABEL} >/dev/null 2>&1 || true; "
            f"sleep 0.5; launchctl bootstrap {domain} {q_target} >/dev/null 2>&1 "
            f"|| launchctl load -w {q_target} >/dev/null 2>&1 || true"
        )
        subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True

    if plat == "win32":
        exe_b64 = base64.b64encode(watch_cmd[0].encode("utf-8")).decode("ascii")
        arg_b64 = base64.b64encode(subprocess.list2cmdline(watch_cmd[1:]).encode("utf-8")).decode("ascii")
        triggers = ["(New-ScheduledTaskTrigger -Daily -At 6am)"]
        if wake_at is not None:
            triggers.append(f"(New-ScheduledTaskTrigger -Once -At '{wake_at.strftime('%Y-%m-%dT%H:%M:%S')}')")
        ps = (
            f"$exe=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{exe_b64}')); "
            f"$arg=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{arg_b64}')); "
            "$a=New-ScheduledTaskAction -Execute $exe -Argument $arg; "
            f"$t=@({','.join(triggers)}); "
            "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries "
            "-DontStopIfGoingOnBatteries; "
            f"Register-ScheduledTask -TaskName '{WIN_TASK_NAME}' -Action $a -Trigger $t -Settings $s -Force | Out-Null"
        )
        try:
            rc, _, _ = _default_run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps])
            return rc == 0
        except Exception:
            return False
    return False
