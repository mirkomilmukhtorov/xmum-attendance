"""Native desktop notifications and read-only open-attendance watcher."""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .client import get_kl_now, is_open_for_student, run_attendance_checkin


def _escape_applescript(text: str) -> str:
    return str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _escape_ps_single(text: str) -> str:
    return str(text or "").replace("'", "''").replace("\r", " ").replace("\n", " ")


def _default_run_notify(cmd: List[str]) -> int:
    kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10}
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(cmd, **kwargs)
    return int(proc.returncode)


def send_notification(
    title: str,
    message: str,
    *,
    platform: Optional[str] = None,
    run_fn: Optional[Callable[[List[str]], Any]] = None,
) -> bool:
    """Display a native desktop notification on macOS, Windows 10/11, or Linux."""
    plat = platform or sys.platform
    runner = run_fn or _default_run_notify

    try:
        if plat == "darwin":
            script = (
                f'display notification "{_escape_applescript(message)}" '
                f'with title "{_escape_applescript(title)}" sound name "Glass"'
            )
            res = runner(["osascript", "-e", script])
            rc = res[0] if isinstance(res, tuple) else int(res)
            return rc == 0

        if plat == "win32":
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                f"$n.BalloonTipTitle = '{_escape_ps_single(title)}'; "
                f"$n.BalloonTipText = '{_escape_ps_single(message)}'; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(6000); "
                "Start-Sleep -Seconds 6; "
                "$n.Dispose()"
            )
            res = runner(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script])
            rc = res[0] if isinstance(res, tuple) else int(res)
            return rc == 0

        if shutil.which("notify-send") or run_fn is not None:
            res = runner(["notify-send", str(title), str(message)])
            rc = res[0] if isinstance(res, tuple) else int(res)
            return rc == 0
    except Exception:
        return False
    return False


def _hhmm_to_minutes(hhmm: str) -> Optional[int]:
    parts = str(hhmm or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def is_near_class_window(classes: List[Dict[str, Any]], now_hhmm: str, lead_minutes: int = 10) -> bool:
    """Return True if any scheduled class is within [start - lead_minutes, end]."""
    now_m = _hhmm_to_minutes(now_hhmm)
    if now_m is None:
        return False
    for c in classes or []:
        start_m = _hhmm_to_minutes(str(c.get("startClassTime") or ""))
        end_m = _hhmm_to_minutes(str(c.get("endClassTime") or ""))
        if start_m is None or end_m is None:
            continue
        if (start_m - lead_minutes) <= now_m <= end_m:
            return True
    return False


class AttendanceWatcher:
    """Polls today's schedule in read-only mode and notifies when attendance opens."""

    def __init__(
        self,
        username: str,
        password: str,
        *,
        on_open_classes: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], None]] = None,
        on_status_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        active_interval: float = 45.0,
        idle_interval: float = 300.0,
        check_fn: Callable[..., Dict[str, Any]] = run_attendance_checkin,
        notify_fn: Callable[[str, str], bool] = send_notification,
        now_fn: Callable[[], Tuple[str, str, int, int]] = get_kl_now,
    ) -> None:
        self.username = username
        self.password = password
        self.on_open_classes = on_open_classes
        self.on_status_update = on_status_update
        self.on_error = on_error
        self.active_interval = float(active_interval)
        self.idle_interval = float(idle_interval)
        self.check_fn = check_fn
        self.notify_fn = notify_fn
        self.now_fn = now_fn

        self.notified_keys: Set[str] = set()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def poll_once(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
        """Run one read-only schedule check. Never auto-submits attendance."""
        outcome = self.check_fn(self.username, self.password, status_only=True)
        classes: List[Dict[str, Any]] = list(outcome.get("classes") or [])
        date_iso = str(outcome.get("date_iso") or self.now_fn()[0])
        _, now_hhmm, _, _ = self.now_fn()

        open_list = [c for c in classes if is_open_for_student(c)]
        newly_opened: List[Dict[str, Any]] = []
        for c in open_list:
            key = f"{date_iso}:{c.get('settingId') or c.get('courseCode') or ''}"
            if key not in self.notified_keys:
                self.notified_keys.add(key)
                newly_opened.append(c)

        if newly_opened:
            first = newly_opened[0]
            title_parts = " ".join(p for p in (first.get("courseCode"), first.get("courseName")) if p) or "Class"
            room = first.get("roomName") or "Campus"
            self.notify_fn(
                "XMUM Attendance Open",
                f"{title_parts} ({room}) is open — check in once seated.",
            )
            if self.on_open_classes is not None:
                self.on_open_classes(newly_opened, classes)

        if self.on_status_update is not None:
            self.on_status_update(outcome)

        near = bool(open_list) or is_near_class_window(classes, now_hhmm)
        return outcome, newly_opened, near

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            wait_sec = self.idle_interval
            try:
                _, _, near = self.poll_once()
                wait_sec = self.active_interval if near else self.idle_interval
            except Exception as exc:
                if self.on_error is not None:
                    self.on_error(exc)
                wait_sec = self.active_interval
            self._stop_event.wait(wait_sec)

    def start(self) -> None:
        if self.is_running():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
