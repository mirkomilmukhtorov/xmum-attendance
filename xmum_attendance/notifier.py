"""Native desktop notifications and smart back-to-back open-attendance watcher."""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .client import (
    AuthError,
    fetch_classes_for_date,
    get_kl_now,
    get_status_code,
    is_open_for_student,
    is_signed_in,
)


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
                "$n.ShowBalloonTip(7000); "
                "Start-Sleep -Seconds 7; "
                "$n.Dispose()"
            )
            res = runner(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-Command", ps_script])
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


def compute_next_poll_delay(
    classes: List[Dict[str, Any]],
    now_hhmm: str,
    *,
    lead_minutes: int = 10,
    active_interval: float = 8.0,
    idle_interval: float = 300.0,
) -> Tuple[float, Optional[Dict[str, Any]]]:
    """Compute adaptive poll interval so back-to-back classes are checked fast from start-10m."""
    for c in classes or []:
        if is_open_for_student(c):
            return float(active_interval), c

    now_m = _hhmm_to_minutes(now_hhmm)
    if now_m is None:
        return float(idle_interval), None

    unsigned = [
        c for c in (classes or [])
        if not is_signed_in(c) and get_status_code(c) != "2"
    ]

    for c in unsigned:
        start_m = _hhmm_to_minutes(str(c.get("startClassTime") or ""))
        end_m = _hhmm_to_minutes(str(c.get("endClassTime") or ""))
        if start_m is None or end_m is None:
            continue
        if (start_m - lead_minutes) <= now_m <= end_m:
            return float(active_interval), c

    next_candidates: List[Tuple[int, Dict[str, Any]]] = []
    for c in unsigned:
        start_m = _hhmm_to_minutes(str(c.get("startClassTime") or ""))
        if start_m is not None and now_m < (start_m - lead_minutes):
            next_candidates.append((start_m - lead_minutes, c))

    if next_candidates:
        next_candidates.sort(key=lambda item: item[0])
        wake_m, next_cls = next_candidates[0]
        secs_until = max(float(active_interval), float((wake_m - now_m) * 60))
        return min(float(idle_interval), secs_until), next_cls

    return float(idle_interval), None


class AttendanceWatcher:
    """Polls today's schedule in read-only mode (fast 8s near/during class, rolls to next class)."""

    def __init__(
        self,
        username: str,
        password: str,
        *,
        on_open_classes: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], None]] = None,
        on_status_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        active_interval: float = 8.0,
        idle_interval: float = 300.0,
        lead_minutes: int = 10,
        check_fn: Optional[Callable[..., Dict[str, Any]]] = None,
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
        self.lead_minutes = int(lead_minutes)
        self.check_fn = check_fn
        self.notify_fn = notify_fn
        self.now_fn = now_fn

        self.notified_keys: Set[str] = set()
        self._last_date: str = ""
        self._session: Optional[Dict[str, Any]] = None
        self._semester_id: Optional[str] = None
        self._last_delay: float = self.idle_interval
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def poll_once(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
        """Run one read-only schedule check. Never auto-submits attendance."""
        date_now, now_hhmm, _, _ = self.now_fn()
        if self._last_date and date_now != self._last_date:
            self.notified_keys.clear()
        self._last_date = date_now

        if self.check_fn is not None:
            outcome = self.check_fn(self.username, self.password, status_only=True)
        else:
            outcome = fetch_classes_for_date(
                self.username,
                self.password,
                date_iso=date_now,
                session=self._session,
                semester_id=self._semester_id,
            )
            self._session = outcome.get("session")
            self._semester_id = outcome.get("semester_id")

        classes: List[Dict[str, Any]] = list(outcome.get("classes") or [])
        date_iso = str(outcome.get("date_iso") or date_now)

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

        delay, _ = compute_next_poll_delay(
            classes,
            now_hhmm,
            lead_minutes=self.lead_minutes,
            active_interval=self.active_interval,
            idle_interval=self.idle_interval,
        )
        self._last_delay = delay
        near = bool(open_list) or is_near_class_window(classes, now_hhmm, lead_minutes=self.lead_minutes)
        return outcome, newly_opened, near

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            wait_sec = self.idle_interval
            try:
                self.poll_once()
                wait_sec = self._last_delay
            except AuthError as exc:
                self._session = None
                if self.on_error is not None:
                    self.on_error(exc)
                self._stop_event.set()
                break
            except Exception as exc:
                self._session = None
                if self.on_error is not None:
                    self.on_error(exc)
                wait_sec = max(self.active_interval, 20.0)
            self._stop_event.wait(wait_sec)

    def start(self) -> None:
        if self.is_running():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
