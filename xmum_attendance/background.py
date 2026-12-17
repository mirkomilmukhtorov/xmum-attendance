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

from ._platform import app_data_path, clean_relaunch_env as _clean_relaunch_env, run_cmd

MAC_LAUNCH_AGENT_LABEL = "com.xmum.attendance.watch"
WIN_RUN_REG_NAME = "XMUM-Attendance-Watch"
WIN_TASK_NAME = "XMUM-Attendance-Wake"
_WIN_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def default_pid_path(platform: Optional[str] = None) -> Path:
    return app_data_path("watch.pid", ".xmum-attendance-watch.pid", platform=platform)


def default_launch_agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MAC_LAUNCH_AGENT_LABEL}.plist"


def default_watch_log_path(platform: Optional[str] = None) -> Path:
    return app_data_path("watch.log", "Library/Logs/xmum-attendance-watch.log", platform=platform)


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
    my_pid = str(os.getpid())
    for _ in range(3):
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, my_pid.encode("utf-8"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            try:
                old_raw = target.read_text(encoding="utf-8").strip()
                old_pid = int(old_raw) if old_raw else -1
                if old_pid == os.getpid():
                    return True
                if old_pid > 0 and _is_pid_alive(old_pid):
                    return False
            except FileNotFoundError:
                continue
            except Exception:
                pass
            try:
                target.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                return False
    return False


def release_watch_lock(pid_path: Optional[Path] = None, *, platform: Optional[str] = None) -> None:
    target = pid_path or default_pid_path(platform=platform)
    try:
        if target.is_file() and target.read_text(encoding="utf-8").strip() == str(os.getpid()):
            target.unlink()
    except Exception:
        pass


def _default_run(cmd: List[str]) -> tuple[int, str, str]:
    return run_cmd(cmd, timeout=10)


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
        login_xml = build_macos_plist(watch_cmd, log_path, wake_at, run_at_load=True)
        boot_xml = login_xml if imminent else build_macos_plist(watch_cmd, log_path, wake_at, run_at_load=False)
        try:
            current_xml = target.read_text(encoding="utf-8")
            if current_xml in (boot_xml, login_xml):
                return False  # unchanged -> no reload, prevents RunAtLoad restart loops
            target.write_text(boot_xml, encoding="utf-8")
        except Exception:
            return False
        domain = f"gui/{getattr(os, 'getuid', lambda: 501)()}" if hasattr(os, "getuid") else "gui/501"
        q_target = shlex.quote(str(target))
        restore_login = ""
        if not imminent:
            q_tmp = shlex.quote(f"{target}.tmp")
            restore_login = (
                f"; printf '%s' {shlex.quote(login_xml)} > {q_tmp} && mv -f {q_tmp} {q_target} >/dev/null 2>&1 || true"
            )
        script = (
            f"sleep 1; launchctl bootout {domain}/{MAC_LAUNCH_AGENT_LABEL} >/dev/null 2>&1 || true; "
            f"sleep 0.5; launchctl bootstrap {domain} {q_target} >/dev/null 2>&1 "
            f"|| launchctl load -w {q_target} >/dev/null 2>&1 || true"
            f"{restore_login}"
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
