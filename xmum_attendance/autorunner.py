"""Event-gated background runner: sleeps until 10 min before a class, signs in, then sleeps/exits.

Outside class windows the process only sleeps (no Wi-Fi scans, no network). Inside a window it
polls the schedule every ``active_interval`` seconds, attempts check-in once the class is open,
and stops immediately for that class after success. When no unsigned class remains today it
exits (``exit_when_idle=True``) or sleeps until tomorrow (``False``).
"""
from __future__ import annotations

import inspect
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ._platform import parse_hhmm_minutes as _hhmm_to_minutes
from .client import (
    AuthError,
    PortalError,
    _is_truthy_flag,
    close_session,
    fetch_classes_for_date,
    get_kl_now,
    get_status_code,
    is_class_ended,
    is_not_applicable,
    is_on_leave,
    is_open_for_student,
    is_signed_in,
    select_open_classes,
)
from .notifier import send_notification

SUCCESS_STATUSES = ("signed_in", "already_signed_in")


def pending_classes(
    classes: List[Dict[str, Any]],
    now_m: int,
    *,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Unsigned, non-cancelled classes that have not ended yet (including active +5 min grace)."""
    out: List[Dict[str, Any]] = []
    for c in classes or []:
        if (
            is_signed_in(c)
            or is_not_applicable(c)
            or is_on_leave(c)
            or _is_truthy_flag(c.get("teacherMarkedAbsentLocked"))
            or is_class_ended(c, today_iso=today_iso, now_hhmm=now_hhmm)
        ):
            continue
        end_m = _hhmm_to_minutes(str(c.get("endClassTime") or ""))
        start_m = _hhmm_to_minutes(str(c.get("startClassTime") or ""))
        if start_m is None or end_m is None:
            continue
        if now_m > end_m and not is_open_for_student(c, today_iso=today_iso, now_hhmm=now_hhmm):
            continue
        out.append(c)
    return out


def in_window(
    c: Dict[str, Any],
    now_m: int,
    lead_minutes: int,
    *,
    today_iso: Optional[str] = None,
    now_hhmm: Optional[str] = None,
) -> bool:
    start_m = _hhmm_to_minutes(str(c.get("startClassTime") or ""))
    end_m = _hhmm_to_minutes(str(c.get("endClassTime") or ""))
    if start_m is None or end_m is None:
        return False
    if (start_m - lead_minutes) <= now_m <= end_m:
        return True
    return now_m > end_m and is_open_for_student(c, today_iso=today_iso, now_hhmm=now_hhmm)


def seconds_until_next_window(pending: List[Dict[str, Any]], now_m: int, lead_minutes: int) -> Optional[float]:
    waits = []
    for c in pending:
        start_m = _hhmm_to_minutes(str(c.get("startClassTime") or ""))
        if start_m is not None and now_m < start_m - lead_minutes:
            waits.append((start_m - lead_minutes - now_m) * 60.0)
    return min(waits) if waits else None


class AutoCheckinRunner:
    def __init__(
        self,
        username: str,
        password: str,
        *,
        checkin_fn: Callable[..., Tuple[Optional[Dict[str, Any]], Dict[str, Any]]],
        lead_minutes: int = 10,
        active_interval: float = 15.0,
        error_interval: float = 60.0,
        slice_seconds: float = 30.0,
        fetch_fn: Callable[..., Dict[str, Any]] = fetch_classes_for_date,
        notify_fn: Callable[[str, str], bool] = send_notification,
        now_fn: Callable[[], Tuple[str, str, int, int]] = get_kl_now,
        log_fn: Callable[[str], None] = lambda _m: None,
        initial_session: Optional[Dict[str, Any]] = None,
        initial_semester_id: Optional[str] = None,
        on_session_update: Optional[Callable[[Dict[str, Any], str], None]] = None,
    ) -> None:
        self.username = username
        self.password = password
        self.checkin_fn = checkin_fn
        self.lead_minutes = lead_minutes
        self.active_interval = active_interval
        self.error_interval = error_interval
        self.slice_seconds = max(0.01, slice_seconds)
        self.fetch_fn = fetch_fn
        self.notify_fn = notify_fn
        self.now_fn = now_fn
        self.log = log_fn
        self._on_session_update = on_session_update
        self._stop = threading.Event()
        self._session: Optional[Dict[str, Any]] = initial_session
        self._semester_id: Optional[str] = initial_semester_id
        self._done_keys: set = set()
        self._last_date: str = ""
        self._had_classes_today: bool = False
        self.next_wake: Optional[float] = None

    def stop(self) -> None:
        self._stop.set()

    def _sleep(self, seconds: float) -> None:
        """Sleep in short slices; wall-clock re-check is done by the caller's loop."""
        self._stop.wait(max(0.0, min(seconds, self.slice_seconds)))

    @staticmethod
    def _key(date_iso: str, c: Dict[str, Any]) -> str:
        return f"{date_iso}:{c.get('settingId') or c.get('courseCode') or ''}:{c.get('startClassTime')}"

    def step(self) -> Tuple[str, float]:
        """One iteration. Returns (state, sleep_seconds); state in {'idle','wait','active','done'}."""
        date_now, now_hhmm, _, _ = self.now_fn()
        if self._last_date and self._last_date != date_now:
            self._had_classes_today = False
            self._done_keys.clear()
        self._last_date = date_now
        now_m = _hhmm_to_minutes(now_hhmm) or 0
        outcome = self.fetch_fn(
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
        if self._on_session_update is not None and self._session is not None:
            try:
                self._on_session_update(self._session, str(self._semester_id or ""))
            except Exception:
                pass
        classes = list(outcome.get("classes") or [])
        if not classes and self._had_classes_today:
            close_session(self._session)
            self._session = None
            raise PortalError("Transient empty schedule response while classes are scheduled today")
        if classes:
            self._had_classes_today = True
        pending = [
            c
            for c in pending_classes(classes, now_m, today_iso=date_now, now_hhmm=now_hhmm)
            if self._key(date_now, c) not in self._done_keys
        ]

        if not pending:
            return "idle", 0.0

        active = [c for c in pending if in_window(c, now_m, self.lead_minutes, today_iso=date_now, now_hhmm=now_hhmm)]
        if not active:
            wait = seconds_until_next_window(pending, now_m, self.lead_minutes)
            return "wait", float(wait if wait is not None else 3600.0)

        open_active = select_open_classes(active, today_iso=date_now, now_hhmm=now_hhmm)
        if open_active:
            self.log("Class open — signing in")
            checkin_kw: Dict[str, Any] = {"date_iso": date_now}
            try:
                params = inspect.signature(self.checkin_fn).parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if has_var_kw or "session" in params:
                    checkin_kw["session"] = self._session
                if has_var_kw or "semester_id" in params:
                    checkin_kw["semester_id"] = self._semester_id
                if (has_var_kw or "prefetched" in params) and self._session is not None:
                    checkin_kw["prefetched"] = {
                        "status": "status_only",
                        "date_iso": date_now,
                        "semester_id": self._semester_id,
                        "classes": classes,
                        "session": self._session,
                    }
            except (TypeError, ValueError):
                pass
            result, _wifi = self.checkin_fn(self.username, self.password, **checkin_kw)
            res_sess = (result or {}).get("session")
            if res_sess is not None:
                if res_sess is not self._session:
                    close_session(self._session)
                self._session = res_sess
                if (result or {}).get("semester_id"):
                    self._semester_id = (result or {}).get("semester_id")
                if self._on_session_update is not None:
                    try:
                        self._on_session_update(self._session, str(self._semester_id or ""))
                    except Exception:
                        pass
            status = (result or {}).get("status")
            if status in SUCCESS_STATUSES:
                open_keys = {self._key(date_now, c) for c in open_active}
                raw_results = list((result or {}).get("results") or [])
                done_targets = [
                    r for r in raw_results
                    if r.get("submitted") or r.get("verified") or ("submitted" not in r and "verified" not in r)
                ]
                if (result or {}).get("course"):
                    done_targets.append((result or {})["course"])
                targets_to_mark = done_targets if (done_targets or raw_results) else open_active
                marked_open = False
                for c in targets_to_mark:
                    key = self._key(date_now, c)
                    self._done_keys.add(key)
                    if key in open_keys:
                        marked_open = True
                if marked_open:
                    self.notify_fn("XMUM Attendance", "Signed in successfully.")
                    self.log("Signed in")
                    return "active", 0.0
                self.log("Check-in returned success without marking open class done; retrying on interval")
            else:
                self.log(f"Check-in not completed ({status}): {(result or {}).get('message') or ''}")
        return "active", self.active_interval

    def run(self) -> int:
        """Run until nothing is left to do now, then return. ``self.next_wake`` (epoch) is set
        when the OS scheduler should start us again; None means 'next regular daily start'."""
        errors = 0
        while not self._stop.is_set():
            try:
                state, delay = self.step()
                errors = 0
            except AuthError as exc:
                self.log(f"Auth error, stopping: {exc}")
                close_session(self._session)
                self._session = None
                self.notify_fn("XMUM Attendance", "Background check-in stopped: login failed. Update your password.")
                return 0
            except Exception as exc:  # network etc.
                self.log(f"Error: {exc}")
                close_session(self._session)
                self._session = None
                errors += 1
                if errors >= 5:
                    self.next_wake = time.time() + 600
                    return 0
                self._sleep_until(self.error_interval)
                continue

            if state == "idle":
                self.log("No more classes today")
                return 0
            if state == "wait":
                if delay <= 120.0:
                    # Wait briefly in-process so LaunchAgent minute-granularity reloads never miss the wake minute.
                    self._sleep_until(delay)
                    continue
                # Leave the process; the OS scheduler restarts us at the window start.
                self.next_wake = time.time() + delay
                self.log(f"Next class window in {int(delay)}s — exiting until then")
                return 0
            self._sleep_until(delay)
        return 0

    def _sleep_until(self, seconds: float) -> None:
        deadline = time.time() + seconds
        while not self._stop.is_set():
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            self._sleep(remaining)
