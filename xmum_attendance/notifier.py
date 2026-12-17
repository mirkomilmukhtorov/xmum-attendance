"""Native desktop notifications and smart back-to-back open-attendance watcher."""
from __future__ import annotations

import base64
import shutil
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from ._platform import parse_hhmm_minutes as _hhmm_to_minutes, run_cmd
from .client import (
    AuthError,
    PortalError,
    _is_truthy_flag,
    close_session,
    fetch_classes_for_date,
    get_kl_now,
    get_status_code,
    is_class_ended,
    is_open_for_student,
    is_signed_in,
    select_open_classes,
)


def _escape_applescript(text: str) -> str:
    return str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _escape_ps_single(text: str) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    for ch in ("'", "\u2018", "\u2019", "\u201a", "\u201b"):
        s = s.replace(ch, "''")
    return s


def _ps_b64_utf8_expr(text: str) -> str:
    clean = str(text or "").replace("\r", " ").replace("\n", " ")
    b64 = base64.b64encode(clean.encode("utf-8")).decode("ascii")
    return f"[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}'))"


def _default_run_notify(cmd: List[str], *, timeout: int = 10) -> int:
    rc, _, _ = run_cmd(cmd, timeout=timeout)
    return rc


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
                "try { "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                f"$n.BalloonTipTitle = {_ps_b64_utf8_expr(title)}; "
                f"$n.BalloonTipText = {_ps_b64_utf8_expr(message)}; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(5000); "
                "Start-Sleep -Seconds 5; "
                "} finally { "
                "$n.Visible = $false; "
                "$n.Dispose() "
                "}"
            )
            cmd = ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-Command", ps_script]
            if run_fn is None:
                res = _default_run_notify(cmd, timeout=20)
            else:
                res = runner(cmd)
            rc = res[0] if isinstance(res, tuple) else int(res)
            return rc == 0

        if shutil.which("notify-send") or run_fn is not None:
            res = runner(["notify-send", str(title), str(message)])
            rc = res[0] if isinstance(res, tuple) else int(res)
            return rc == 0
    except Exception:
        return False
    return False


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
    today_iso: Optional[str] = None,
    lead_minutes: int = 10,
    active_interval: float = 8.0,
    resync_interval: float = 3600.0,
    day_done_interval: float = 10800.0,
    rollover_offset_minutes: int = 5,
) -> Tuple[float, Optional[Dict[str, Any]]]:
    """Compute adaptive poll interval: 8s inside [start-10m, end], otherwise sleep until next start-10m (hourly resync) or overnight."""
    for c in classes or []:
        if is_open_for_student(c, today_iso=today_iso, now_hhmm=now_hhmm):
            return float(active_interval), c

    now_m = _hhmm_to_minutes(now_hhmm)
    if now_m is None:
        return float(resync_interval), None

    unsigned = [
        c for c in (classes or [])
        if not is_signed_in(c)
        and get_status_code(c) != "2"
        and not _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))
        and not is_class_ended(c, today_iso=today_iso, now_hhmm=now_hhmm)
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
        return min(float(resync_interval), secs_until), next_cls

    secs_to_rollover = ((24 * 60 - now_m) + int(rollover_offset_minutes)) * 60
    return min(float(day_done_interval), max(float(active_interval), float(secs_to_rollover))), None


class AttendanceWatcher:
    """Polls today's schedule in read-only mode (8s near/during class, sleeps until 10 min before next class otherwise)."""

    def __init__(
        self,
        username: str,
        password: str,
        *,
        on_open_classes: Optional[Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], None]] = None,
        on_status_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        active_interval: float = 8.0,
        resync_interval: float = 3600.0,
        day_done_interval: float = 10800.0,
        error_backoff: Tuple[float, ...] = (20.0, 60.0, 300.0, 900.0, 1800.0),
        active_error_cap: float = 60.0,
        wake_check_interval: float = 60.0,
        lead_minutes: int = 10,
        check_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        notify_fn: Callable[[str, str], bool] = send_notification,
        now_fn: Callable[[], Tuple[str, str, int, int]] = get_kl_now,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self.username = username
        self.password = password
        self.on_open_classes = on_open_classes
        self.on_status_update = on_status_update
        self.on_error = on_error
        self.active_interval = float(active_interval)
        self.resync_interval = float(resync_interval)
        self.day_done_interval = float(day_done_interval)
        self.error_backoff = tuple(float(x) for x in error_backoff) or (20.0,)
        self.active_error_cap = float(active_error_cap)
        self.wake_check_interval = max(0.01, float(wake_check_interval))
        self.lead_minutes = int(lead_minutes)
        self.check_fn = check_fn
        self.notify_fn = notify_fn
        self.now_fn = now_fn
        self.time_fn = time_fn

        self.notified_keys: Set[str] = set()
        self._last_date: str = ""
        self._session: Optional[Dict[str, Any]] = None
        self._semester_id: Optional[str] = None
        self._last_classes: List[Dict[str, Any]] = []
        self._consecutive_errors: int = 0
        self._last_delay: float = self.resync_interval
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def poll_once(self, *, stop_event: Optional[threading.Event] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
        """Run one read-only schedule check. Never auto-submits attendance."""
        evt = stop_event or self._stop_event
        date_now, now_hhmm, _, _ = self.now_fn()
        prev_same_day_classes = list(self._last_classes) if self._last_date == date_now else []
        if self._last_date and date_now != self._last_date:
            self.notified_keys.clear()
            self._last_classes = []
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
            new_sess = outcome.get("session")
            if new_sess is not self._session:
                close_session(self._session)
            self._session = new_sess
            self._semester_id = outcome.get("semester_id")

        if evt.is_set():
            return outcome, [], False

        classes: List[Dict[str, Any]] = list(outcome.get("classes") or [])
        if not classes and prev_same_day_classes:
            close_session(self._session)
            self._session = None
            self._last_classes = prev_same_day_classes
            raise PortalError("Transient empty schedule response while classes are scheduled today")
        self._last_classes = classes
        date_iso = str(outcome.get("date_iso") or date_now)

        open_list = select_open_classes(classes, today_iso=date_now, now_hhmm=now_hhmm)
        newly_opened: List[Dict[str, Any]] = []
        for c in open_list:
            key = f"{date_iso}:{c.get('settingId') or c.get('courseCode') or ''}"
            if key not in self.notified_keys:
                self.notified_keys.add(key)
                newly_opened.append(c)

        if newly_opened and not evt.is_set():
            first = newly_opened[0]
            title_parts = " ".join(p for p in (first.get("courseCode"), first.get("courseName")) if p) or "Class"
            room = first.get("roomName") or "Campus"
            self.notify_fn(
                "XMUM Attendance Open",
                f"{title_parts} ({room}) is open — check in once seated.",
            )
            if self.on_open_classes is not None and not evt.is_set():
                self.on_open_classes(newly_opened, classes)

        if self.on_status_update is not None and not evt.is_set():
            self.on_status_update(outcome)

        delay, _ = compute_next_poll_delay(
            classes,
            now_hhmm,
            today_iso=date_now,
            lead_minutes=self.lead_minutes,
            active_interval=self.active_interval,
            resync_interval=self.resync_interval,
            day_done_interval=self.day_done_interval,
        )
        self._last_delay = delay
        near = bool(open_list) or is_near_class_window(classes, now_hhmm, lead_minutes=self.lead_minutes)
        return outcome, newly_opened, near

    def _next_error_delay(self) -> float:
        idx = max(0, min(self._consecutive_errors, len(self.error_backoff)) - 1)
        delay = self.error_backoff[idx]
        if self._last_classes:
            try:
                date_now, now_hhmm, _, _ = self.now_fn()
                d, _ = compute_next_poll_delay(
                    self._last_classes,
                    now_hhmm,
                    today_iso=date_now,
                    lead_minutes=self.lead_minutes,
                    active_interval=self.active_interval,
                    resync_interval=self.resync_interval,
                    day_done_interval=self.day_done_interval,
                )
                if d <= self.active_interval:
                    delay = min(delay, self.active_error_cap)
            except Exception:
                pass
        return float(delay)

    def _sleep_until(self, deadline: float, stop_event: Optional[threading.Event] = None) -> None:
        """Wait in short slices against wall-clock time so Mac sleep (paused monotonic timers) can't delay wakeups."""
        evt = stop_event or self._stop_event
        while not evt.is_set():
            remaining = deadline - self.time_fn()
            if remaining <= 0:
                return
            if evt.wait(min(remaining, self.wake_check_interval)):
                return

    def join(self, timeout: Optional[float] = None) -> None:
        t = self._thread
        if t is not None:
            t.join(timeout)

    def _loop(self, stop_event: Optional[threading.Event] = None) -> None:
        evt = stop_event or self._stop_event
        while not evt.is_set():
            try:
                self.poll_once(stop_event=evt)
                self._consecutive_errors = 0
                wait_sec = self._last_delay
            except AuthError as exc:
                close_session(self._session)
                self._session = None
                if self.on_error is not None and not evt.is_set():
                    self.on_error(exc)
                evt.set()
                break
            except Exception as exc:
                close_session(self._session)
                self._session = None
                self._consecutive_errors += 1
                if self.on_error is not None and not evt.is_set():
                    self.on_error(exc)
                wait_sec = self._next_error_delay()
            if evt.is_set():
                break
            self._sleep_until(self.time_fn() + wait_sec, stop_event=evt)

    def start(self) -> None:
        if self.is_running():
            return
        evt = threading.Event()
        self._stop_event = evt
        self._thread = threading.Thread(target=self._loop, args=(evt,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        close_session(self._session)
        self._session = None
