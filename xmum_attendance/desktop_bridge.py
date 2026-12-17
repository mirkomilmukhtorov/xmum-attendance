"""Localhost HTTP + SSE state bridge for the native WebView desktop UI (macOS WKWebView & Windows WebView2)."""
from __future__ import annotations

import datetime as _dt
import hmac
import http.server
import inspect
import json
import re
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from .background import disable_background_watch, is_background_watch_installed
from .client import (
    PORTAL_ATTENDANCE_URL,
    AuthError,
    fetch_academic_calendar,
    fetch_attendance_summary,
    fetch_classes_for_date,
    get_date_calendar_info,
    get_kl_now,
    get_status_code,
    is_class_ended,
    is_open_for_student,
    is_signed_in,
    offset_date_iso,
    select_open_classes,
)
from .credentials import (
    clear_credentials,
    clear_schedule_cache,
    list_saved_accounts,
    load_credentials,
    load_prefs,
    load_schedule_cache,
    remove_saved_account,
    save_credentials,
    save_prefs,
    save_schedule_cache,
    switch_saved_account,
)
from .notifier import AttendanceWatcher, send_notification
from .room_ap import (
    MacOSWifiObserver,
    check_room_ap_match,
    find_room_for_bssid,
    get_current_wifi_info,
    get_live_wifi_telemetry,
    is_ap_hud_enabled,
    report_verified_room_ap,
    request_macos_location_access,
    send_active_heartbeat,
)
from .updater import (
    apply_update,
    can_auto_update,
    check_for_update,
    cleanup_staged_update,
    clear_auto_update_failure,
    commit_staged_update,
    detect_install_location_prompt,
    format_update_error,
    install_app_to_standard_location,
    is_transient_network_error,
    record_auto_update_failure,
    should_attempt_auto_update,
    stage_update,
)


def _resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / rel


def _format_bytes(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _format_download_note(downloaded: int, total: int, speed_bps: int) -> str:
    if total > 0 and downloaded > 0:
        base = f"{_format_bytes(downloaded)} / {_format_bytes(total)}"
    elif downloaded > 0:
        base = _format_bytes(downloaded)
    elif total > 0:
        base = f"0.0 MB / {_format_bytes(total)}"
    else:
        base = "Downloading package…"
    if speed_bps >= 1024 and (total <= 0 or downloaded < total):
        return f"{base} · {_format_bytes(speed_bps)}/s"
    return base


def _compute_wifi_poll_interval(info: Optional[Dict[str, Any]], *, platform: Optional[str] = None) -> float:
    """Adaptive Wi-Fi poll interval to cut CPU/subprocess wakeups off-campus or without CoreWLAN."""
    plat = platform or sys.platform
    ssid = str((info or {}).get("ssid") or "").strip().lower()
    on_campus = ssid in ("student", "student-5g") or ssid.startswith("student-") or ssid.startswith("student ")
    if not on_campus:
        return 30.0
    inproc_corewlan = plat == "darwin" and bool((info or {}).get("bssid")) and not bool((info or {}).get("redacted"))
    return 10.0 if inproc_corewlan else 20.0


def _supports_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _day_key_for_offset(offset: int) -> str:
    if offset == -1:
        return "yesterday"
    if offset == 0:
        return "today"
    if offset == 1:
        return "tomorrow"
    return "custom"


def _format_compact_date(date_iso: str, today_iso: Optional[str] = None) -> str:
    try:
        d = _dt.date.fromisoformat(str(date_iso)[:10])
    except Exception:
        return str(date_iso or "")
    ref_year = d.year
    if today_iso:
        try:
            ref_year = _dt.date.fromisoformat(str(today_iso)[:10]).year
        except Exception:
            pass
    base = f"{d.strftime('%a, %b')} {d.day}"
    return base if d.year == ref_year else f"{base}, {d.year}"


def _today_idle_status(classes: List[Dict[str, Any]]) -> str:
    relevant = [c for c in (classes or []) if get_status_code(c) != "2"]
    if relevant and all(is_signed_in(c) for c in relevant):
        return "All signed in"
    return "No open attendance"


def _serialize_class(cls: Dict[str, Any], day_key: str, *, day_offset: Optional[int] = None) -> Dict[str, Any]:
    if day_offset is None:
        day_offset = -1 if day_key == "yesterday" else (1 if day_key == "tomorrow" else 0)
    signed = is_signed_in(cls)
    open_now = (day_offset == 0) and is_open_for_student(cls)
    code_st = get_status_code(cls)
    ended = is_class_ended(cls)

    if signed:
        badge, tone = "Signed In", "success"
    elif open_now:
        badge, tone = "Open", "warn"
    elif code_st == "2":
        badge, tone = "N/A", "neutral"
    elif day_offset > 0:
        badge, tone = "Upcoming", "info"
    elif day_offset < 0:
        badge, tone = ("Absent", "danger") if cls.get("settingId") else ("Past", "neutral")
    elif ended:
        badge, tone = ("Absent", "danger") if cls.get("settingId") else ("Ended", "neutral")
    else:
        badge, tone = "Not Open", "neutral"

    room = str(cls.get("roomName") or "Campus").strip() or "Campus"
    room_num = str(cls.get("roomNumber") or "").strip()
    title = " ".join(p for p in (cls.get("courseCode"), cls.get("courseName")) if p) or "Class"
    start_t = str(cls.get("startClassTime") or "--:--")
    end_t = str(cls.get("endClassTime") or "--:--")

    return {
        "courseCode": str(cls.get("courseCode") or ""),
        "courseName": str(cls.get("courseName") or ""),
        "title": title,
        "roomName": room,
        "roomNumber": room_num,
        "roomLabel": room,
        "startClassTime": start_t,
        "endClassTime": end_t,
        "timeRange": f"{start_t} – {end_t}",
        "settingId": str(cls.get("settingId") or ""),
        "canCheckin": open_now,
        "badge": badge,
        "badgeTone": tone,
    }


def _serialize_course_summary(course: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(course, dict):
        return None
    title = " ".join(p for p in (course.get("courseCode"), course.get("courseName")) if p) or "Class"
    room = str(course.get("roomName") or "Campus").strip() or "Campus"
    start_t = str(course.get("startClassTime") or "")
    end_t = str(course.get("endClassTime") or "")
    return {
        "courseCode": str(course.get("courseCode") or ""),
        "courseName": str(course.get("courseName") or ""),
        "title": title,
        "roomName": room,
        "roomLabel": room,
        "startClassTime": start_t,
        "endClassTime": end_t,
        "timeRange": f"{start_t} – {end_t}" if (start_t and end_t) else "",
        "settingId": str(course.get("settingId") or ""),
    }


class DesktopController:
    """Thread-safe state machine driving the native WebView desktop app."""

    def __init__(
        self,
        args: Any,
        *,
        on_tray_status: Optional[Callable[[str, str], None]] = None,
        on_restore_window: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        on_window_drag: Optional[Callable[[], None]] = None,
        on_request_location: Optional[Callable[[], None]] = None,
        checkin_runner: Optional[Callable[..., Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]] = None,
        fetch_date_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        fetch_stats_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        fetch_calendar_fn: Callable[..., Dict[str, Any]] = fetch_academic_calendar,
        load_creds_fn: Callable[[], Tuple[str, str]] = load_credentials,
        save_creds_fn: Callable[[str, str], Any] = save_credentials,
        list_accounts_fn: Callable[[], List[str]] = list_saved_accounts,
        switch_account_fn: Callable[[str], Any] = switch_saved_account,
        remove_account_fn: Callable[[str], Any] = remove_saved_account,
        clear_creds_fn: Callable[[], Any] = clear_credentials,
        load_prefs_fn: Callable[[], Dict[str, Any]] = load_prefs,
        save_prefs_fn: Callable[[Dict[str, Any]], Any] = save_prefs,
        load_schedule_cache_fn: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        save_schedule_cache_fn: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        clear_schedule_cache_fn: Optional[Callable[[Optional[str]], Any]] = None,
        wifi_info_fn: Callable[[], Dict[str, Any]] = get_current_wifi_info,
        wifi_observer_cls: Optional[Any] = None,
        hud_telemetry_fn: Callable[..., Dict[str, Any]] = get_live_wifi_telemetry,
        check_ap_fn: Callable[..., Dict[str, Any]] = check_room_ap_match,
        report_ap_fn: Callable[..., Any] = report_verified_room_ap,
        find_room_fn: Callable[..., str] = find_room_for_bssid,
        update_check_fn: Callable[..., Optional[Dict[str, Any]]] = check_for_update,
        update_apply_fn: Callable[..., Dict[str, Any]] = apply_update,
        update_stage_fn: Callable[..., Dict[str, Any]] = stage_update,
        update_commit_fn: Callable[..., Dict[str, Any]] = commit_staged_update,
        can_auto_update_fn: Callable[[], bool] = can_auto_update,
        install_prompt_fn: Callable[[], Optional[Dict[str, Any]]] = detect_install_location_prompt,
        install_move_fn: Callable[[], Dict[str, Any]] = install_app_to_standard_location,
        updater_state_path: Optional[Path] = None,
        auto_restart_delay: float = 4.0,
        update_poll_interval: float = 4 * 3600.0,
        heartbeat_fn: Callable[..., Any] = send_active_heartbeat,
        notify_fn: Callable[[str, str], Any] = send_notification,
        open_url_fn: Callable[[str], Any] = webbrowser.open,
        watcher_cls: Any = AttendanceWatcher,
        enable_background_threads: bool = True,
    ) -> None:
        self.args = args
        self._on_tray_status = on_tray_status
        self._on_restore_window = on_restore_window
        self._on_quit = on_quit
        self._on_window_drag = on_window_drag
        self._on_request_location = on_request_location

        if checkin_runner is None:
            from .app import _run_checkin_with_ap_refresh

            checkin_runner = _run_checkin_with_ap_refresh
        self._checkin_runner = checkin_runner
        self._fetch_date_fn = fetch_date_fn or fetch_classes_for_date
        self._fetch_stats_fn = fetch_stats_fn or fetch_attendance_summary
        self._fetch_calendar_fn = fetch_calendar_fn
        self._load_creds = load_creds_fn
        self._save_creds = save_creds_fn
        self._list_accounts = list_accounts_fn
        self._switch_account = switch_account_fn
        self._remove_account = remove_account_fn
        self._clear_creds = clear_creds_fn
        self._load_prefs = load_prefs_fn
        self._save_prefs = save_prefs_fn
        self._load_schedule_cache = (
            load_schedule_cache_fn
            if load_schedule_cache_fn is not None
            else (load_schedule_cache if enable_background_threads else (lambda _u: None))
        )
        self._save_schedule_cache = (
            save_schedule_cache_fn
            if save_schedule_cache_fn is not None
            else (save_schedule_cache if enable_background_threads else (lambda _u, _s: None))
        )
        self._clear_schedule_cache = (
            clear_schedule_cache_fn
            if clear_schedule_cache_fn is not None
            else (clear_schedule_cache if enable_background_threads else (lambda _u=None: None))
        )
        self._wifi_info_fn = wifi_info_fn
        self._wifi_observer_cls = (
            wifi_observer_cls
            if wifi_observer_cls is not None
            else (MacOSWifiObserver if (enable_background_threads and sys.platform == "darwin") else None)
        )
        self._wifi_observer: Optional[Any] = None
        self._hud_telemetry_fn = hud_telemetry_fn
        self._check_ap_fn = check_ap_fn
        self._report_ap_fn = report_ap_fn
        self._find_room_fn = find_room_fn
        self._update_check_fn = update_check_fn
        self._update_apply_fn = update_apply_fn
        self._update_stage_fn = update_stage_fn
        self._update_commit_fn = update_commit_fn
        self._can_auto_update_fn = can_auto_update_fn
        self._install_prompt_fn = install_prompt_fn
        self._install_move_fn = install_move_fn
        self._updater_state_path = updater_state_path
        self._auto_restart_delay = max(0.05, float(auto_restart_delay))
        self._update_poll_interval = max(1.0, float(update_poll_interval))
        self._heartbeat_fn = heartbeat_fn
        self._notify_fn = notify_fn
        self._open_url_fn = open_url_fn
        self._watcher_cls = watcher_cls
        self._enable_bg = enable_background_threads

        self.hud_enabled = is_ap_hud_enabled(cli_flag=bool(getattr(args, "ap_hud", False)))
        self._sync_on = not bool(getattr(args, "no_ap_sync", False))
        self._stop_event = threading.Event()
        self._cond = threading.Condition()
        self._seq = 0

        self._prefs: Dict[str, Any] = dict(self._load_prefs())
        prefs_changed = False
        if not self._prefs.get("watch_enabled", True):
            self._prefs["watch_enabled"] = True
            prefs_changed = True
        if not self._prefs.get("sync_room_ap", True):
            self._prefs["sync_room_ap"] = True
            prefs_changed = True
        if prefs_changed:
            try:
                self._save_prefs(self._prefs)
            except Exception:
                pass

        self._session: Optional[Dict[str, Any]] = None
        self._semester_id: Optional[str] = None
        self._schedule_cache: Dict[str, Dict[str, Any]] = {}
        self._stats_cache: Optional[Dict[str, Any]] = None
        self._calendar_cache: Optional[Dict[str, Any]] = None
        self._hydrated_user: str = ""
        self._prewarm_running: bool = False
        self._last_today: Dict[str, Any] = {}
        self._active_user_cache: str = ""
        self._saved_accounts_cache: List[str] = []
        self._active_req_id = 0
        self._active_offset = 0
        self._auto_checked_ids: set[str] = set()
        self._watcher: Optional[Any] = None
        self._bg_watch_cleaned = False
        self._update_raw: Optional[Dict[str, Any]] = None
        self._staged_update: Optional[Dict[str, Any]] = None
        self._staged_committed: bool = False
        self._auto_restart_canceled: bool = False
        self._auto_restart_seq: int = 0
        self._dismissed_update_ver: str = ""
        self._checkin_in_flight: bool = False
        self._wifi_cond = threading.Condition()
        self._window_visible: bool = True
        self._wifi_refresh_seq: int = 0
        self._refresh_account_cache()

        self._view: Dict[str, Any] = {
            "screen": "loading",
            "headline": "Starting…",
            "detail": "",
            "activeDay": "today",
            "dayOffset": 0,
        }
        self._previous_view: Optional[Dict[str, Any]] = None
        self._previous_offset: int = 0
        self._previous_user: str = ""
        self._wifi_chip: Dict[str, Any] = {
            "state": "checking",
            "label": "Campus Wi-Fi",
            "detail": "",
        }
        self._hud_snap: Optional[Dict[str, Any]] = (
            {
                "kind": "neutral",
                "headline": "Scanning live Wi-Fi AP…",
                "detail": "Private AP monitor · live",
                "showUnlock": False,
            }
            if self.hud_enabled
            else None
        )
        self._update_view: Optional[Dict[str, Any]] = None
        self._install_prompt: Optional[Dict[str, Any]] = None
        if not self._prefs.get("dismiss_install_prompt", False):
            try:
                detected_prompt = self._install_prompt_fn()
                if isinstance(detected_prompt, dict):
                    self._install_prompt = dict(detected_prompt)
            except Exception:
                self._install_prompt = None

    def _emit_locked(self) -> None:
        self._seq += 1
        self._cond.notify_all()

    def _set_tray(self, text: str, symbol: str) -> None:
        if self._on_tray_status is not None:
            try:
                self._on_tray_status(text, symbol)
            except Exception:
                pass

    def _refresh_account_cache(self) -> Tuple[str, str]:
        try:
            u, p = self._load_creds()
        except Exception:
            u, p = "", ""
        try:
            saved = list(self._list_accounts())
        except Exception:
            saved = []
        with self._cond:
            self._active_user_cache = str(u or "")
            self._saved_accounts_cache = saved
        return str(u or ""), str(p or "")

    def get_state(self) -> Dict[str, Any]:
        with self._cond:
            return {
                "seq": self._seq,
                "version": __version__,
                "platform": sys.platform,
                "hudEnabled": self.hud_enabled,
                "prefs": {
                    "refresh_wifi": bool(self._prefs.get("refresh_wifi", True)),
                    "auto_checkin_ap": bool(self._prefs.get("auto_checkin_ap", False)),
                },
                "activeUser": self._active_user_cache,
                "savedAccounts": list(self._saved_accounts_cache),
                "view": dict(self._view),
                "wifiChip": dict(self._wifi_chip),
                "hud": dict(self._hud_snap) if self._hud_snap is not None else None,
                "update": dict(self._update_view) if self._update_view is not None else None,
                "installPrompt": dict(self._install_prompt) if self._install_prompt is not None else None,
            }

    def wait_for_change(self, last_seq: int, timeout: float = 20.0) -> Optional[Dict[str, Any]]:
        with self._cond:
            if self._seq == last_seq and not self._stop_event.is_set():
                self._cond.wait(timeout=timeout)
            if self._stop_event.is_set():
                return None
            if self._seq == last_seq:
                return None
        return self.get_state()

    def _stop_watcher(self) -> None:
        w = self._watcher
        self._watcher = None
        if w is not None:
            try:
                w.stop()
            except Exception:
                pass

    def _handle_watcher_open(
        self,
        newly_opened: List[Dict[str, Any]],
        all_classes: List[Dict[str, Any]],
    ) -> str:
        if not newly_opened or self._stop_event.is_set():
            return "noop"
        with self._cond:
            scr = self._view.get("screen")
            if self._checkin_in_flight or scr == "login":
                return "noop"
            if scr == "error" and (self._view.get("askPin") or self._view.get("isAuthError")):
                return "noop"
        first = newly_opened[0]
        room = str(first.get("roomName") or "").strip()
        sid = str(first.get("settingId") or "").strip()
        code_lbl = str(first.get("courseCode") or first.get("courseName") or "Class").strip()

        auto_on = bool(self._prefs.get("auto_checkin_ap", False))
        if auto_on and room and sid and sid not in self._auto_checked_ids:
            try:
                ap_res = self._check_ap_fn(room, sync_enabled=self._sync_on)
            except Exception:
                ap_res = {}
            if isinstance(ap_res, dict) and ap_res.get("status") == "matched":
                self._auto_checked_ids.add(sid)
                self.start_checkin(target_setting_id=sid, auto_triggered=True)
                return "auto_checkin"

        try:
            self._notify_fn("Attendance open", f"{code_lbl} ({room or 'Campus'}) is open.")
        except Exception:
            pass
        self._show_open_alert(first, all_classes)
        if self._on_restore_window is not None:
            try:
                self._on_restore_window()
            except Exception:
                pass
        return "alert"

    def _start_watcher(self, *, seed_open: bool = False) -> None:
        self._stop_watcher()
        if not self._enable_bg or self._stop_event.is_set():
            return
        u, p = self._load_creds()
        if not u or not p:
            return

        def on_open(newly_opened: List[Dict[str, Any]], all_classes: List[Dict[str, Any]]) -> None:
            self._handle_watcher_open(newly_opened, all_classes)

        try:
            # Controller handles notifications inside _handle_watcher_open to avoid duplicates on auto check-in.
            w = self._watcher_cls(u, p, on_open_classes=on_open, notify_fn=lambda _t, _m: True)
            if seed_open:
                today_iso, now_hhmm, _, _ = get_kl_now()
                with self._cond:
                    cached_today = self._schedule_cache.get(today_iso)
                    raw_classes = list((cached_today or {}).get("classes") or self._last_today.get("raw_classes") or [])
                if raw_classes and hasattr(w, "notified_keys"):
                    for c in select_open_classes(raw_classes, today_iso=today_iso, now_hhmm=now_hhmm):
                        w.notified_keys.add(f"{today_iso}:{c.get('settingId') or c.get('courseCode') or ''}")
            self._watcher = w
            w.start()
        except Exception:
            pass

    def _launch_ap_report(self, course: Dict[str, Any]) -> None:
        room = str((course or {}).get("roomName") or "").strip()
        if not room or not self._enable_bg:
            return

        def bg() -> None:
            try:
                self._report_ap_fn(room, self._wifi_info_fn(), sync_enabled=self._sync_on)
            except Exception:
                pass

        threading.Thread(target=bg, daemon=True).start()

    def _date_cal_meta(self, date_iso: str, classes: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        return get_date_calendar_info(date_iso, calendar=self._calendar_cache, classes=classes)

    def _current_week_label(self) -> str:
        today_iso = get_kl_now()[0]
        raw_cls = list(self._last_today.get("raw_classes") or [])
        lbl = str(get_date_calendar_info(today_iso, calendar=self._calendar_cache, classes=raw_cls).get("weekLabel") or "")
        if lbl:
            return lbl
        cal = self._calendar_cache or {}
        wk = cal.get("currentWeek")
        if wk is not None:
            return f"W{wk}"
        return ""

    def _index_semester_classes_locked(
        self,
        sem_classes: Optional[List[Dict[str, Any]]],
        *,
        calendar: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not sem_classes:
            return
        today_iso = get_kl_now()[0]
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for cls in sem_classes:
            d = str((cls or {}).get("arrangeDate") or "").strip()[:10]
            if len(d) == 10 and d != today_iso:
                grouped.setdefault(d, []).append(cls)
        for d, rows in grouped.items():
            rows.sort(key=lambda r: str(r.get("startClassTime") or ""))
            self._schedule_cache[d] = {
                "date_iso": d,
                "classes": rows,
                "semester_id": self._semester_id,
                "session": self._session,
            }
        cal = calendar or self._calendar_cache
        if isinstance(cal, dict):
            for d in (cal.get("weeksByDate") or {}):
                if d != today_iso and d not in grouped:
                    existing = self._schedule_cache.get(d)
                    if existing is None or existing.get("offline"):
                        self._schedule_cache[d] = {
                            "date_iso": d,
                            "classes": [],
                            "semester_id": self._semester_id,
                            "session": self._session,
                        }

    def _ensure_calendar_bg(
        self,
        session: Optional[Dict[str, Any]],
        semester_id: Optional[str],
        *,
        force_stats: bool = False,
    ) -> None:
        """Background-prewarm Academic Calendar, Stats, and full semester day cache in parallel."""
        if not self._enable_bg or session is None or self._stop_event.is_set():
            return
        with self._cond:
            cal_obj = self._calendar_cache
            need_cal = (
                cal_obj is None
                or bool(cal_obj.get("_offline"))
                or (bool(semester_id) and str(cal_obj.get("semesterId") or "") != str(semester_id))
            )
            need_stats = bool(force_stats) or (self._stats_cache is None)
            if (not need_cal and not need_stats) or self._prewarm_running:
                return
            self._prewarm_running = True
            owner_user = self._active_user_cache

        def bg() -> None:
            cal: Optional[Dict[str, Any]] = None
            stats_res: Optional[Dict[str, Any]] = None
            try:
                u, p = self._load_creds()
                if owner_user and str(u or "").strip().upper() != owner_user:
                    return

                def _do_cal() -> Optional[Dict[str, Any]]:
                    if not need_cal:
                        return None
                    try:
                        return self._fetch_calendar_fn(session, semester_id=semester_id)
                    except Exception:
                        return None

                def _do_stats() -> Optional[Dict[str, Any]]:
                    if not need_stats or not u or not p:
                        return None
                    try:
                        return self._fetch_stats_fn(u, p, session=session, semester_id=semester_id)
                    except Exception:
                        return None

                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f_cal = pool.submit(_do_cal)
                    f_stats = pool.submit(_do_stats)
                    cal = f_cal.result()
                    stats_res = f_stats.result()
            finally:
                persist_user = ""
                with self._cond:
                    self._prewarm_running = False
                    if self._stop_event.is_set() or (owner_user and self._active_user_cache != owner_user):
                        return
                    changed = False
                    valid_cal = isinstance(cal, dict) and bool(cal.get("weeksByDate"))
                    if valid_cal:
                        self._calendar_cache = cal
                        if self._last_today.get("view"):
                            tv = self._last_today["view"]
                            tmeta = get_date_calendar_info(tv.get("dateIso", ""), calendar=cal, classes=self._last_today.get("raw_classes"))
                            tv["weekLabel"] = tmeta["weekLabel"]
                            tv["holiday"] = tmeta["holiday"]
                        scr = self._view.get("screen")
                        if scr in ("today", "schedule") and self._view.get("dateIso"):
                            raw_c = self._last_today.get("raw_classes") if scr == "today" else None
                            meta = get_date_calendar_info(self._view["dateIso"], calendar=cal, classes=raw_c)
                            self._view["weekLabel"] = meta["weekLabel"]
                            self._view["holiday"] = meta["holiday"]
                            changed = True
                        elif scr == "stats" and cal.get("currentWeek") is not None:
                            self._view["weekLabel"] = f"W{cal['currentWeek']}"
                            changed = True
                    if isinstance(stats_res, dict):
                        payload = {
                            "semesterId": str(stats_res.get("semesterId") or self._semester_id or ""),
                            "thresholdPercent": int(stats_res.get("thresholdPercent") or 80),
                            "overallRatePercent": stats_res.get("overallRatePercent"),
                            "atRiskCount": int(stats_res.get("atRiskCount") or 0),
                            "courses": list(stats_res.get("courses") or []),
                        }
                        self._stats_cache = dict(payload)
                        self._index_semester_classes_locked(
                            stats_res.get("semesterClasses"),
                            calendar=(cal if valid_cal else self._calendar_cache),
                        )
                    persist_user = self._active_user_cache if (valid_cal or isinstance(stats_res, dict)) else ""
                    if changed:
                        self._emit_locked()
                if persist_user:
                    self._persist_offline_cache(persist_user)

        threading.Thread(target=bg, daemon=True).start()

    def _hydrate_offline_cache(self, username: str) -> bool:
        """Load persisted schedule/calendar/stats for `username` for instant offline viewing."""
        user = str(username or "").strip().upper()
        if not user or user == self._hydrated_user:
            return False
        try:
            snap = self._load_schedule_cache(user)
        except Exception:
            snap = None
        with self._cond:
            self._hydrated_user = user
            if not isinstance(snap, dict):
                return False
            if not self._semester_id and snap.get("semesterId"):
                self._semester_id = str(snap["semesterId"])
            if self._calendar_cache is None and isinstance(snap.get("calendar"), dict):
                cal_snap = dict(snap["calendar"])
                cal_snap["_offline"] = True
                self._calendar_cache = cal_snap
            if self._stats_cache is None and isinstance(snap.get("stats"), dict):
                self._stats_cache = dict(snap["stats"])
            days = snap.get("days")
            loaded_any = False
            if isinstance(days, dict):
                for date_iso, rows in days.items():
                    d = str(date_iso or "").strip()[:10]
                    if len(d) != 10 or not isinstance(rows, list):
                        continue
                    if d not in self._schedule_cache:
                        self._schedule_cache[d] = {
                            "date_iso": d,
                            "classes": list(rows),
                            "semester_id": self._semester_id,
                            "session": None,
                            "offline": True,
                        }
                        loaded_any = True
            return loaded_any or isinstance(snap.get("stats"), dict)

    def _persist_offline_cache(self, username: str) -> None:
        user = str(username or "").strip().upper()
        if not user:
            return
        with self._cond:
            days = {
                d: list(entry.get("classes") or [])
                for d, entry in self._schedule_cache.items()
                if isinstance(entry, dict)
            }
            if not days and self._stats_cache is None and self._calendar_cache is None:
                return
            snapshot: Dict[str, Any] = {
                "semesterId": str(self._semester_id or ""),
                "days": days,
            }
            if isinstance(self._calendar_cache, dict):
                snapshot["calendar"] = {k: v for k, v in self._calendar_cache.items() if k != "_offline"}
            if isinstance(self._stats_cache, dict):
                snapshot["stats"] = dict(self._stats_cache)

        def _write() -> None:
            try:
                self._save_schedule_cache(user, snapshot)
            except Exception:
                pass

        if self._enable_bg:
            threading.Thread(target=_write, daemon=True).start()
        else:
            _write()

    def _cleanup_legacy_bg_once(self) -> None:
        if self._bg_watch_cleaned or not self._enable_bg:
            return
        self._bg_watch_cleaned = True
        try:
            if is_background_watch_installed():
                threading.Thread(target=disable_background_watch, daemon=True).start()
        except Exception:
            pass

    def start(self) -> None:
        if getattr(self.args, "reset", False):
            self._clear_creds()
            try:
                self._clear_schedule_cache(None)
            except Exception:
                pass

        if self._enable_bg:
            threading.Thread(target=self._update_poll_loop, daemon=True).start()
            if self._sync_on:
                threading.Thread(target=lambda: self._heartbeat_fn(sync_enabled=True), daemon=True).start()
            if self.hud_enabled:
                threading.Thread(target=self._hud_loop, daemon=True).start()
            else:
                threading.Thread(target=self._wifi_chip_loop, daemon=True).start()
            if sys.platform == "darwin" and getattr(sys, "frozen", False):
                req_loc = self._on_request_location or request_macos_location_access
                threading.Timer(0.6, req_loc).start()

        u, p = self._refresh_account_cache()
        if len(self._saved_accounts_cache) > 1 and not getattr(self.args, "status", False):
            self.show_login(previous_user=u, allow_back=False, chooser_mode=True)
        elif u and p:
            self._hydrate_offline_cache(u)
            self.start_checkin()
        else:
            self.show_login()

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._auto_restart_seq += 1
            if self._staged_update is not None and not self._staged_committed:
                try:
                    self._commit_staged_locked(relaunch=False)
                except Exception:
                    pass
        self._stop_watcher()
        obs = self._wifi_observer
        self._wifi_observer = None
        if obs is not None:
            try:
                obs.stop()
            except Exception:
                pass
        with self._wifi_cond:
            self._wifi_cond.notify_all()
        with self._cond:
            self._cond.notify_all()

    def _notify_wifi_changed(self) -> None:
        with self._wifi_cond:
            self._wifi_refresh_seq += 1
            self._wifi_cond.notify_all()

    def set_window_visible(self, visible: bool) -> None:
        flag = bool(visible)
        with self._wifi_cond:
            was_visible = self._window_visible
            self._window_visible = flag
            if flag and not was_visible:
                self._wifi_refresh_seq += 1
            self._wifi_cond.notify_all()

    def _wait_wifi_cycle(self, delay: Optional[float], *, since_seq: Optional[int] = None) -> bool:
        """Wait for `delay`s (or indefinitely when delay is None / window hidden) with zero busy polling."""
        with self._wifi_cond:
            seq = self._wifi_refresh_seq if since_seq is None else since_seq
            if delay is None:
                while not self._stop_event.is_set() and (not self._window_visible or self._wifi_refresh_seq == seq):
                    self._wifi_cond.wait()
                return self._stop_event.is_set()
            while not self._stop_event.is_set() and not self._window_visible:
                self._wifi_cond.wait()
            if self._stop_event.is_set():
                return True
            if self._wifi_refresh_seq != seq:
                return False
            self._wifi_cond.wait(timeout=max(0.1, float(delay)))
            while not self._stop_event.is_set() and not self._window_visible:
                self._wifi_cond.wait()
            return self._stop_event.is_set()

    def _wait_until_checkin_settles(self, max_wait: float = 25.0) -> None:
        deadline = time.monotonic() + max(0.0, float(max_wait))
        with self._cond:
            while not self._stop_event.is_set() and self._checkin_in_flight:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=min(1.0, rem))

    def _update_poll_loop(self) -> None:
        if self._update_check_fn is check_for_update:
            if self._stop_event.wait(0.8):
                return
            # Let initial Wi-Fi reconnect & check-in finish so DNS is stable before hitting GitHub
            self._wait_until_checkin_settles(max_wait=25.0)
        retried_initial = False
        while not self._stop_event.is_set():
            ok = self._poll_updates_bg()
            if not ok and not retried_initial and self._update_check_fn is check_for_update:
                retried_initial = True
                if self._stop_event.wait(30.0):
                    break
                self._wait_until_checkin_settles(max_wait=20.0)
                continue
            if self._stop_event.wait(self._update_poll_interval):
                break

    def _is_safe_to_auto_restart_locked(self) -> bool:
        if self._stop_event.is_set() or self._checkin_in_flight:
            return False
        screen = str(self._view.get("screen") or "")
        if screen in ("loading", "login", "open_alert"):
            return False
        if screen == "error" and (self._view.get("askPin") or self._view.get("isAuthError")):
            return False
        if screen == "today":
            for row in self._view.get("classes") or []:
                if isinstance(row, dict) and row.get("canCheckin"):
                    return False
        return True

    def _pause_auto_restart_countdown_locked(self, note: str = "Will update after check-in · or on quit") -> None:
        self._auto_restart_seq += 1
        if self._staged_update is not None and not self._staged_committed and self._update_view is not None:
            if self._update_view.get("state") == "countdown":
                ver = str(self._update_view.get("version") or self._staged_update.get("version") or "").lstrip("vV")
                self._update_view.update(
                    {
                        "state": "staged",
                        "phase": "staged",
                        "progress": 1.0,
                        "indeterminate": False,
                        "speedBps": 0,
                        "countdownSec": 0,
                        "headline": f"v{ver} ready" if ver else "Update ready",
                        "note": note,
                    }
                )

    def _commit_staged_locked(self, *, relaunch: bool) -> Dict[str, Any]:
        if self._staged_update is None or self._staged_committed:
            return {"status": "already_committed"}
        staged = dict(self._staged_update)
        res = self._update_commit_fn(staged, relaunch=relaunch)
        self._staged_committed = True
        self._auto_restart_seq += 1
        if relaunch and self._update_view is not None:
            ver = str(self._update_view.get("version") or staged.get("version") or "").lstrip("vV")
            self._update_view.update(
                {
                    "state": "restarting",
                    "phase": "restarting",
                    "progress": 1.0,
                    "indeterminate": False,
                    "speedBps": 0,
                    "countdownSec": 0,
                    "headline": f"Updated to v{ver}" if ver else "Update ready",
                    "note": "Restarting Attendance…",
                }
            )
            self._emit_locked()
        return res

    def _maybe_start_auto_restart_countdown_locked(self) -> None:
        if self._staged_update is None or self._staged_committed or self._stop_event.is_set():
            return
        ver = str(
            (self._update_view or {}).get("version")
            or self._staged_update.get("version")
            or ""
        ).lstrip("vV")
        if self._auto_restart_canceled:
            if self._update_view is not None and self._update_view.get("state") != "staged":
                self._update_view.update(
                    {
                        "state": "staged",
                        "phase": "staged",
                        "progress": 1.0,
                        "indeterminate": False,
                        "speedBps": 0,
                        "countdownSec": 0,
                        "headline": f"v{ver} ready" if ver else "Update ready",
                        "note": "Will install automatically when you quit",
                    }
                )
                self._emit_locked()
            return
        if not self._is_safe_to_auto_restart_locked():
            if self._update_view is not None:
                self._update_view.update(
                    {
                        "state": "staged",
                        "phase": "staged",
                        "progress": 1.0,
                        "indeterminate": False,
                        "speedBps": 0,
                        "countdownSec": 0,
                        "headline": f"v{ver} ready" if ver else "Update ready",
                        "note": "Will update after check-in · or on quit",
                    }
                )
                self._emit_locked()
            return
        if self._update_view is not None and self._update_view.get("state") == "countdown":
            return

        self._auto_restart_seq += 1
        my_seq = self._auto_restart_seq
        delay_sec = self._auto_restart_delay
        init_secs = max(1, int(round(delay_sec)))
        if self._update_view is None:
            self._update_view = {
                "version": ver,
                "error": "",
                "downloadedBytes": 0,
                "totalBytes": 0,
            }
        self._update_view.update(
            {
                "version": ver,
                "state": "countdown",
                "phase": "restarting",
                "progress": 1.0,
                "indeterminate": False,
                "speedBps": 0,
                "countdownSec": init_secs,
                "headline": f"v{ver} ready to install" if ver else "Update ready to install",
                "note": f"Restarting in {init_secs}s… Login stays saved",
                "error": "",
            }
        )
        self._emit_locked()

        def countdown_worker() -> None:
            remaining = delay_sec
            while remaining > 0:
                step = min(1.0, remaining)
                if self._stop_event.wait(step):
                    return
                remaining = max(0.0, remaining - step)
                with self._cond:
                    if my_seq != self._auto_restart_seq or self._staged_committed or self._auto_restart_canceled:
                        return
                    if not self._is_safe_to_auto_restart_locked():
                        self._pause_auto_restart_countdown_locked()
                        self._emit_locked()
                        return
                    if remaining > 0.05 and self._update_view is not None:
                        secs_left = max(1, int(round(remaining)))
                        self._update_view["countdownSec"] = secs_left
                        self._update_view["note"] = f"Restarting in {secs_left}s… Login stays saved"
                        self._emit_locked()

            should_quit = False
            with self._cond:
                if my_seq != self._auto_restart_seq or self._staged_committed or self._auto_restart_canceled:
                    return
                if not self._is_safe_to_auto_restart_locked():
                    self._pause_auto_restart_countdown_locked()
                    self._emit_locked()
                    return
                try:
                    res = self._commit_staged_locked(relaunch=True)
                    should_quit = str(res.get("status") or "") == "restarting"
                except Exception as exc:
                    if self._update_view is not None:
                        self._update_view.update(
                            {
                                "state": "error",
                                "phase": "error",
                                "indeterminate": False,
                                "speedBps": 0,
                                "countdownSec": 0,
                                "headline": "Update failed",
                                "note": str(exc) or "Could not apply update.",
                                "error": str(exc),
                            }
                        )
                        self._emit_locked()
            if should_quit and self._on_quit is not None:
                threading.Timer(0.35, self._on_quit).start()

        threading.Thread(target=countdown_worker, daemon=True).start()

    def _start_update_worker(self, *, auto_mode: bool) -> Dict[str, Any]:
        with self._cond:
            upd_info = dict(self._update_raw) if self._update_raw else None
            if not upd_info or not self._update_view:
                return {"ok": False, "error": "No update available"}
            ver = str(
                self._update_view.get("version")
                or upd_info.get("version")
                or upd_info.get("tag")
                or ""
            ).lstrip("vV")

            # If already staged for this version, commit immediately on manual trigger or arm countdown on auto
            if self._staged_update is not None and not self._staged_committed:
                if not auto_mode:
                    try:
                        res = self._commit_staged_locked(relaunch=True)
                    except Exception as exc:
                        self._update_view.update(
                            {
                                "state": "error",
                                "phase": "error",
                                "indeterminate": False,
                                "speedBps": 0,
                                "headline": "Update failed",
                                "note": str(exc) or "Could not apply update.",
                                "error": str(exc),
                            }
                        )
                        self._emit_locked()
                        return {"ok": False, "error": str(exc)}
                    if str(res.get("status") or "") == "restarting" and self._on_quit is not None:
                        threading.Timer(0.35, self._on_quit).start()
                    return {"ok": True}
                self._maybe_start_auto_restart_countdown_locked()
                return {"ok": True}

            if self._update_view.get("state") in ("updating", "restarting"):
                return {"ok": True}

            self._update_view.update(
                {
                    "state": "updating",
                    "phase": "connecting",
                    "progress": 0.0,
                    "indeterminate": True,
                    "downloadedBytes": 0,
                    "totalBytes": 0,
                    "speedBps": 0,
                    "countdownSec": 0,
                    "auto": bool(auto_mode),
                    "headline": f"Preparing v{ver}…" if ver else "Preparing update…",
                    "note": "Automatic update · connecting…" if auto_mode else "Connecting to GitHub…",
                    "error": "",
                }
            )
            self._emit_locked()

        def run_upd() -> None:
            used_detail = [False]

            def on_detail(detail: Dict[str, Any]) -> None:
                used_detail[0] = True
                phase = str(detail.get("phase") or "downloading")
                raw_prog = detail.get("progress")
                indet = bool(detail.get("indeterminate", raw_prog is None))
                dl_b = int(detail.get("downloadedBytes") or 0)
                tot_b = int(detail.get("totalBytes") or 0)
                spd = int(detail.get("speedBps") or 0)
                msg = str(detail.get("message") or "").strip()

                with self._cond:
                    uv = self._update_view
                    if uv is None:
                        return
                    uv["phase"] = phase
                    uv["indeterminate"] = indet
                    if raw_prog is not None:
                        uv["progress"] = max(0.0, min(1.0, float(raw_prog)))
                    if dl_b > 0 or phase == "downloading":
                        uv["downloadedBytes"] = dl_b
                    if tot_b > 0:
                        uv["totalBytes"] = tot_b
                    uv["speedBps"] = spd if phase == "downloading" else 0

                    if phase == "connecting":
                        uv["headline"] = f"Preparing v{ver}…" if ver else "Preparing update…"
                        uv["note"] = msg or "Connecting to GitHub…"
                    elif phase == "downloading":
                        uv["headline"] = f"Downloading v{ver}" if ver else "Downloading update"
                        uv["note"] = _format_download_note(dl_b, tot_b, spd)
                    elif phase == "installing":
                        uv["headline"] = f"Preparing v{ver}…" if auto_mode else (f"Installing v{ver}…" if ver else "Installing update…")
                        uv["note"] = msg or "Verifying update package…"
                    elif phase == "restarting":
                        uv["headline"] = msg or "Restarting Attendance…"
                        uv["note"] = "Login stays saved"
                    self._emit_locked()

            def on_prog(m: str) -> None:
                if used_detail[0]:
                    return
                text = str(m or "").strip()
                low = text.lower()
                pct_match = re.search(r"(\d{1,3})\s*%", text)
                with self._cond:
                    uv = self._update_view
                    if uv is None:
                        return
                    if pct_match:
                        pct_val = max(0, min(100, int(pct_match.group(1))))
                        uv["phase"] = "downloading"
                        uv["progress"] = pct_val / 100.0
                        uv["indeterminate"] = False
                        uv["headline"] = f"Downloading v{ver}" if ver else "Downloading update"
                        uv["note"] = f"{pct_val}% complete"
                    elif any(k in low for k in ("install", "mount", "copy", "pull", "verify", "finaliz", "prepar")):
                        uv["phase"] = "installing"
                        uv["progress"] = 1.0
                        uv["indeterminate"] = True
                        uv["headline"] = f"Preparing v{ver}…" if auto_mode else (f"Installing v{ver}…" if ver else "Installing update…")
                        uv["note"] = text
                    elif "restart" in low:
                        uv["phase"] = "restarting"
                        uv["progress"] = 1.0
                        uv["indeterminate"] = False
                        uv["headline"] = text
                        uv["note"] = "Login stays saved"
                    else:
                        uv["headline"] = text or uv.get("headline") or "Updating…"
                    self._emit_locked()

            try:
                use_staged_pipeline = auto_mode or (
                    self._update_apply_fn is apply_update and bool(self._can_auto_update_fn())
                )
                if use_staged_pipeline:
                    if _supports_kwarg(self._update_stage_fn, "on_detail"):
                        res = self._update_stage_fn(upd_info, on_progress=on_prog, on_detail=on_detail)
                    else:
                        res = self._update_stage_fn(upd_info, on_progress=on_prog)

                    if str(res.get("status") or "") == "staged":
                        clear_auto_update_failure(state_path=self._updater_state_path)
                        should_quit = False
                        with self._cond:
                            if self._stop_event.is_set():
                                cleanup_staged_update(res)
                                return
                            self._staged_update = dict(res)
                            self._staged_committed = False
                            if not auto_mode:
                                commit_res = self._commit_staged_locked(relaunch=True)
                                should_quit = str(commit_res.get("status") or "") == "restarting"
                            else:
                                self._maybe_start_auto_restart_countdown_locked()
                        if should_quit and self._on_quit is not None:
                            threading.Timer(0.35, self._on_quit).start()
                        return

                    if auto_mode:
                        # Stage not supported for this install mode — revert cleanly to ready banner
                        with self._cond:
                            if self._update_view is not None:
                                self._update_view.update(
                                    {
                                        "state": "ready",
                                        "phase": "ready",
                                        "progress": 0.0,
                                        "indeterminate": False,
                                        "speedBps": 0,
                                        "headline": f"v{ver} available" if ver else "Update available",
                                        "note": "Login stays saved",
                                        "error": "",
                                    }
                                )
                                self._emit_locked()
                        return

                if _supports_kwarg(self._update_apply_fn, "on_detail"):
                    res = self._update_apply_fn(upd_info, on_progress=on_prog, on_detail=on_detail)
                else:
                    res = self._update_apply_fn(upd_info, on_progress=on_prog)
                status = str(res.get("status") or "")
                with self._cond:
                    if self._update_view is not None:
                        if status == "restarting":
                            self._update_view["state"] = "restarting"
                            self._update_view["phase"] = "restarting"
                            self._update_view["progress"] = 1.0
                            self._update_view["indeterminate"] = False
                            self._update_view["speedBps"] = 0
                            self._update_view["headline"] = f"Updated to v{ver}" if ver else "Update ready"
                            self._update_view["note"] = "Restarting Attendance…"
                        else:
                            self._update_view["state"] = "done"
                            self._update_view["phase"] = "done"
                            self._update_view["progress"] = 1.0
                            self._update_view["indeterminate"] = False
                            self._update_view["speedBps"] = 0
                            self._update_view["headline"] = str(res.get("message") or "Update complete")
                            self._update_view["note"] = "Login stays saved"
                        self._emit_locked()
                if status == "restarting" and self._on_quit is not None:
                    threading.Timer(0.65, self._on_quit).start()
            except Exception as exc:
                friendly = format_update_error(exc)
                if auto_mode:
                    if not is_transient_network_error(exc):
                        record_auto_update_failure(ver, friendly, state_path=self._updater_state_path)
                    with self._cond:
                        if self._update_view is not None:
                            self._update_view.update(
                                {
                                    "state": "ready",
                                    "phase": "ready",
                                    "progress": 0.0,
                                    "indeterminate": False,
                                    "speedBps": 0,
                                    "countdownSec": 0,
                                    "headline": f"v{ver} available" if ver else "Update available",
                                    "note": "Login stays saved",
                                    "error": "",
                                }
                            )
                            self._emit_locked()
                else:
                    with self._cond:
                        if self._update_view is not None:
                            self._update_view["state"] = "error"
                            self._update_view["phase"] = "error"
                            self._update_view["indeterminate"] = False
                            self._update_view["speedBps"] = 0
                            self._update_view["headline"] = "Update failed"
                            self._update_view["note"] = friendly
                            self._update_view["error"] = friendly
                            self._emit_locked()

        threading.Thread(target=run_upd, daemon=True).start()
        return {"ok": True}

    def _poll_updates_bg(self) -> bool:
        try:
            if self._update_check_fn is check_for_update:
                info = self._update_check_fn(current_version=__version__, raise_on_error=True)
            else:
                info = self._update_check_fn(current_version=__version__)
        except Exception:
            return False
        if not info or self._stop_event.is_set():
            return info is None and not self._stop_event.is_set()
        ver = str(info.get("version") or info.get("latest_version") or info.get("tag") or "").lstrip("vV")
        can_auto = False
        try:
            can_auto = bool(self._can_auto_update_fn())
        except Exception:
            can_auto = False

        should_auto_stage = False
        with self._cond:
            cur_uv = self._update_view
            if cur_uv is not None and cur_uv.get("state") in ("updating", "restarting"):
                return True
            if self._staged_update is not None:
                staged_ver = str(self._staged_update.get("version") or "").lstrip("vV")
                if staged_ver and staged_ver == ver:
                    return True
                if not self._staged_committed:
                    cleanup_staged_update(self._staged_update)
                self._staged_update = None
                self._staged_committed = False
                self._auto_restart_canceled = False
            if ver and ver == self._dismissed_update_ver:
                return True

            auto_pref = bool(self._prefs.get("auto_update", True))
            has_asset = bool(info.get("asset_url"))
            should_auto_stage = (
                auto_pref
                and can_auto
                and has_asset
                and should_attempt_auto_update(ver, state_path=self._updater_state_path)
            )
            self._update_raw = dict(info)
            self._update_view = {
                "version": ver,
                "headline": f"v{ver} available" if ver else "Update available",
                "note": "Login stays saved",
                "state": "ready",
                "phase": "ready",
                "progress": 0.0,
                "indeterminate": False,
                "downloadedBytes": 0,
                "totalBytes": 0,
                "speedBps": 0,
                "countdownSec": 0,
                "auto": should_auto_stage,
                "error": "",
            }
            self._emit_locked()

        if should_auto_stage:
            self._start_update_worker(auto_mode=True)
        return True

    def _wifi_chip_loop(self) -> None:
        event_driven = False
        obs: Optional[Any] = None
        if self._wifi_observer_cls is not None:
            try:
                obs = self._wifi_observer_cls(self._notify_wifi_changed)
                if obs.start():
                    self._wifi_observer = obs
                    event_driven = True
                else:
                    obs = None
            except Exception:
                obs = None
        try:
            while not self._stop_event.is_set():
                with self._wifi_cond:
                    while not self._stop_event.is_set() and not self._window_visible:
                        self._wifi_cond.wait()
                    cycle_seq = self._wifi_refresh_seq
                if self._stop_event.is_set():
                    break
                try:
                    info = self._wifi_info_fn()
                except Exception:
                    info = {}
                self._apply_wifi_chip(info)
                if event_driven:
                    if self._wait_wifi_cycle(None, since_seq=cycle_seq):
                        break
                    # Coalesce rapid multi-key SCDynamicStore bursts during AP roaming
                    if self._stop_event.wait(0.25):
                        break
                else:
                    delay = _compute_wifi_poll_interval(info)
                    if self._wait_wifi_cycle(delay, since_seq=cycle_seq):
                        break
        finally:
            if obs is not None:
                try:
                    obs.stop()
                except Exception:
                    pass
                if self._wifi_observer is obs:
                    self._wifi_observer = None

    def _apply_wifi_chip(self, info: Dict[str, Any]) -> None:
        ssid = str((info or {}).get("ssid") or "").strip()
        low = ssid.lower()
        on_campus = low in ("student", "student-5g") or low.startswith("student-") or low.startswith("student ")
        bssid = str((info or {}).get("bssid") or "").strip().lower()
        room_now = ""
        if bssid and on_campus:
            try:
                room_now = self._find_room_fn(bssid, remote=self._sync_on)
            except Exception:
                room_now = ""
        ap_tail = f" · {room_now}" if room_now else (f" · {bssid[-8:]}" if bssid and not info.get("redacted") else "")
        if on_campus:
            chip = {"state": "campus", "label": ssid + ap_tail, "detail": bssid}
        elif ssid:
            short = ssid[:16] + ("…" if len(ssid) > 16 else "")
            chip = {"state": "other", "label": short + ap_tail, "detail": bssid}
        else:
            chip = {"state": "none", "label": "No Wi-Fi", "detail": ""}
        with self._cond:
            if chip != self._wifi_chip:
                self._wifi_chip = chip
                self._emit_locked()

    def _hud_target_room(self) -> str:
        today_iso = get_kl_now()[0]
        with self._cond:
            last_view = self._last_today.get("view") or {}
            classes = list(self._last_today.get("classes") or []) if last_view.get("dateIso") == today_iso else []
            if not classes:
                cached = self._schedule_cache.get(today_iso)
                if isinstance(cached, dict):
                    classes = list(cached.get("classes") or [])
        for cls in select_open_classes(classes):
            if cls.get("roomName"):
                return str(cls["roomName"]).strip()
        _, now_hhmm, _, _ = get_kl_now()
        for cls in classes:
            end_t = str(cls.get("endClassTime") or "")
            if end_t and end_t >= now_hhmm and cls.get("roomName"):
                return str(cls["roomName"]).strip()
        for cls in classes:
            if cls.get("roomName"):
                return str(cls["roomName"]).strip()
        return ""

    def _hud_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._wifi_cond:
                while not self._stop_event.is_set() and not self._window_visible:
                    self._wifi_cond.wait()
            if self._stop_event.is_set():
                break
            room = self._hud_target_room()
            try:
                snap = self._hud_telemetry_fn(room, sync_enabled=self._sync_on)
            except Exception:
                snap = None
            if isinstance(snap, dict) and not self._stop_event.is_set():
                self._apply_wifi_chip(snap)
                next_hud = {
                    "kind": str(snap.get("kind") or "neutral"),
                    "headline": str(snap.get("headline") or "Live Wi-Fi telemetry"),
                    "detail": str(snap.get("detail") or ""),
                    "showUnlock": bool(snap.get("redacted")) and bool(snap.get("on_campus")) and (sys.platform == "darwin"),
                }
                with self._cond:
                    if next_hud != self._hud_snap:
                        self._hud_snap = next_hud
                        self._emit_locked()
            if self._wait_wifi_cycle(3.0):
                break

    def show_login(
        self,
        *,
        previous_user: str = "",
        prefill_user: str = "",
        focus_password: bool = False,
        error: str = "",
        allow_back: bool = False,
        chooser_mode: bool = False,
    ) -> None:
        self._stop_watcher()
        clean_prefill = str(prefill_user or "").strip().upper()
        saved_u, _ = self._refresh_account_cache()
        saved = list(self._saved_accounts_cache)
        priority = clean_prefill or str(previous_user or saved_u or "").strip().upper()
        if priority and priority in saved:
            saved = [priority] + [a for a in saved if a != priority]
        with self._cond:
            self._active_req_id += 1
            self._checkin_in_flight = False
            self._pause_auto_restart_countdown_locked("Will update after sign-in · or on quit")
            if allow_back:
                if self._view.get("screen") != "login":
                    self._previous_view = dict(self._view)
                    self._previous_offset = self._active_offset
                    self._previous_user = self._active_user_cache
                can_go_back = bool(
                    self._previous_view is not None
                    and self._active_user_cache
                    and (not self._previous_user or self._previous_user in saved)
                )
            else:
                self._previous_view = None
                self._previous_offset = 0
                self._previous_user = ""
                can_go_back = False
                self._auto_checked_ids.clear()
                self._session = None
                self._semester_id = None
                self._schedule_cache.clear()
                self._stats_cache = None
                self._calendar_cache = None
                self._prewarm_running = False
                self._last_today.clear()
            self._active_offset = 0
            use_chooser = bool(chooser_mode) and bool(saved) and not clean_prefill and not error
            if clean_prefill:
                heading = "Update password"
                subtitle = clean_prefill
            elif use_chooser and can_go_back:
                heading = "Accounts"
                subtitle = "Switch, add, or remove saved accounts"
            elif use_chooser:
                heading = "Choose account"
                subtitle = "Select an account to sign in"
            else:
                heading = "Sign in"
                subtitle = "Login credentials · Saved locally"
            self._view = {
                "screen": "login",
                "heading": heading,
                "subtitle": subtitle,
                "prefillUser": clean_prefill,
                "focusPassword": bool(focus_password),
                "savedAccounts": saved,
                "activeAccount": self._active_user_cache if self._active_user_cache in saved else "",
                "canGoBack": can_go_back,
                "chooserMode": use_chooser,
                "error": error,
                "activeDay": "today",
                "dayOffset": 0,
            }
            self._emit_locked()

    def _show_open_alert(self, course: Dict[str, Any], all_classes: Optional[List[Dict[str, Any]]] = None) -> None:
        summary = _serialize_course_summary(course) or {}
        room = summary.get("roomName") or "Campus"
        with self._cond:
            if all_classes is not None:
                today_iso = get_kl_now()[0]
                self._schedule_cache[today_iso] = {
                    "date_iso": today_iso,
                    "classes": list(all_classes),
                    "semester_id": self._semester_id,
                    "session": self._session,
                }
            self._active_offset = 0
            self._pause_auto_restart_countdown_locked()
            self._view = {
                "screen": "open_alert",
                "activeDay": "today",
                "dayOffset": 0,
                "course": summary,
                "apStatus": "checking",
                "apMessage": "Checking room AP…",
                "ctaLabel": "Check in",
            }
            self._emit_locked()
        code_lbl = course.get("courseCode") or course.get("courseName") or "Class"
        self._set_tray(f"OPEN: {code_lbl} ({room})", "exclamationmark.circle.fill")

        def check_ap_bg() -> None:
            try:
                res = self._check_ap_fn(str(room), sync_enabled=self._sync_on)
            except Exception:
                res = {}
            with self._cond:
                if self._view.get("screen") == "open_alert":
                    self._view["apStatus"] = str(res.get("status") or "unknown")
                    self._view["apMessage"] = str(res.get("message") or "")
                    self._emit_locked()

        if self._enable_bg:
            threading.Thread(target=check_ap_bg, daemon=True).start()

    def _show_error(
        self,
        headline: str,
        msg: str,
        *,
        ask_pin: bool = False,
        is_auth_error: bool = False,
        auth_user: str = "",
        cas_code: str = "",
        target_setting_id: str = "",
    ) -> None:
        clean_user = str(auth_user or "").strip().upper()
        clean_code = str(cas_code or "").strip().upper()
        can_inline_pw = bool(clean_user) and clean_code not in ("NOUSER", "USERLOCK", "USERDISABLED")
        with self._cond:
            if is_auth_error:
                self._last_today.clear()
            if ask_pin or is_auth_error:
                self._pause_auto_restart_countdown_locked()
            self._active_offset = 0
            self._view = {
                "screen": "error",
                "activeDay": "today",
                "dayOffset": 0,
                "headline": headline,
                "message": msg,
                "askPin": bool(ask_pin),
                "isAuthError": bool(is_auth_error),
                "authUser": clean_user,
                "casCode": clean_code,
                "canInlinePw": can_inline_pw,
                "targetSettingId": str(target_setting_id or ""),
                "btnLabel": "Update login" if clean_code == "NOUSER" else "Update credentials",
            }
            self._emit_locked()
        self._set_tray(headline, "exclamationmark.triangle")
        if is_auth_error or ask_pin:
            self._stop_watcher()
        else:
            self._start_watcher(seed_open=True)

    def start_checkin(
        self,
        *,
        pin_code: str = "",
        target_setting_id: str = "",
        auto_triggered: bool = False,
    ) -> None:
        from .app import _auth_error_headline, _is_pin_error

        username, password = self._load_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)

        do_refresh = (
            (not bool(getattr(self.args, "no_wifi_refresh", False)))
            and bool(self._prefs.get("refresh_wifi", True))
            and not bool(pin_code)
            and not bool(auto_triggered)
        )
        no_wifi_switch = bool(getattr(self.args, "no_wifi_switch", False))
        status_only = bool(getattr(self.args, "status", False))
        init_status = (
            "Auto checking in…"
            if auto_triggered
            else (
                "Refreshing Wi-Fi…"
                if (do_refresh and not no_wifi_switch and not status_only)
                else "Checking in…"
            )
        )

        with self._cond:
            self._active_req_id += 1
            self._active_offset = 0
            self._checkin_in_flight = True
            self._pause_auto_restart_countdown_locked()
            req_id = self._active_req_id
            cur_session = self._session
            cur_sem = self._semester_id
            self._view = {
                "screen": "loading",
                "activeDay": "today",
                "dayOffset": 0,
                "headline": init_status,
                "detail": "",
            }
            self._emit_locked()

        def set_progress(*, headline: Optional[str] = None, detail: Optional[str] = None) -> None:
            with self._cond:
                if req_id != self._active_req_id or self._view.get("screen") != "loading":
                    return
                if headline is not None:
                    self._view["headline"] = headline
                if detail is not None:
                    self._view["detail"] = detail
                self._emit_locked()

        def worker() -> None:
            wifi: Dict[str, Any] = {}
            try:
                outcome, wifi = self._checkin_runner(
                    username,
                    password,
                    code=pin_code or getattr(self.args, "code", "") or "",
                    status_only=status_only,
                    no_wifi_switch=no_wifi_switch,
                    do_refresh=do_refresh,
                    sync_on=self._sync_on,
                    session=cur_session,
                    semester_id=cur_sem,
                    target_setting_id=target_setting_id or None,
                    is_cancelled=lambda: (req_id != self._active_req_id) or self._stop_event.is_set(),
                    on_status=lambda m: set_progress(headline=m),
                    on_detail=lambda m: set_progress(detail=m),
                    on_retry=lambda n: set_progress(headline=f"Waiting for network (retry {n})…"),
                )
                with self._cond:
                    if outcome is None or req_id != self._active_req_id or self._stop_event.is_set():
                        return
                    self._session = outcome.get("session")
                    self._semester_id = outcome.get("semester_id")
                    date_iso = outcome.get("date_iso") or get_kl_now()[0]
                    classes = list(outcome.get("classes") or [])
                    self._schedule_cache[date_iso] = {
                        "date_iso": date_iso,
                        "classes": classes,
                        "semester_id": self._semester_id,
                        "session": self._session,
                    }

                st = outcome["status"]
                date_label = _format_compact_date(date_iso, date_iso)
                cal_meta = self._date_cal_meta(date_iso, classes)
                self._persist_offline_cache(username)
                if st == "signed_in":
                    first = outcome["results"][0]
                    today_view = {
                        "screen": "today",
                        "activeDay": "today",
                        "dayOffset": 0,
                        "kind": "signed_in",
                        "headline": "Signed in",
                        "course": _serialize_course_summary(first),
                        "classes": [_serialize_class(c, "today", day_offset=0) for c in classes],
                        "dateIso": date_iso,
                        "dateLabel": date_label,
                        "weekLabel": cal_meta["weekLabel"],
                        "holiday": cal_meta["holiday"],
                        "username": username,
                    }
                    with self._cond:
                        self._last_today = {"raw_classes": classes, "view": today_view, "classes": classes}
                        self._view = dict(today_view)
                        self._emit_locked()
                    self._ensure_calendar_bg(self._session, self._semester_id, force_stats=True)
                    code_lbl = first.get("courseCode") or first.get("courseName") or "Class"
                    room_lbl = first.get("roomName") or "Campus"
                    self._set_tray(f"Signed in: {code_lbl}", "checkmark.circle.fill")
                    if auto_triggered:
                        try:
                            self._notify_fn("Signed in automatically", f"{code_lbl} · {room_lbl}")
                        except Exception:
                            pass
                    self._launch_ap_report(first)
                    self._start_watcher()
                    self._cleanup_legacy_bg_once()
                elif st == "already_signed_in":
                    course = outcome["course"]
                    today_view = {
                        "screen": "today",
                        "activeDay": "today",
                        "dayOffset": 0,
                        "kind": "already_signed_in",
                        "headline": "Already signed in",
                        "course": _serialize_course_summary(course),
                        "classes": [_serialize_class(c, "today", day_offset=0) for c in classes],
                        "dateIso": date_iso,
                        "dateLabel": date_label,
                        "weekLabel": cal_meta["weekLabel"],
                        "holiday": cal_meta["holiday"],
                        "username": username,
                    }
                    with self._cond:
                        self._last_today = {"raw_classes": classes, "view": today_view, "classes": classes}
                        self._view = dict(today_view)
                        self._emit_locked()
                    self._ensure_calendar_bg(self._session, self._semester_id, force_stats=True)
                    code_lbl = course.get("courseCode") or course.get("courseName") or "Class"
                    self._set_tray(f"Signed in: {code_lbl}", "checkmark.circle.fill")
                    self._launch_ap_report(course)
                    self._start_watcher()
                    self._cleanup_legacy_bg_once()
                elif st in ("none_open", "status_only"):
                    headline = _today_idle_status(classes) if st == "none_open" else ""
                    today_view = {
                        "screen": "today",
                        "activeDay": "today",
                        "dayOffset": 0,
                        "kind": st,
                        "headline": headline,
                        "course": None,
                        "classes": [_serialize_class(c, "today", day_offset=0) for c in classes],
                        "dateIso": date_iso,
                        "dateLabel": date_label,
                        "weekLabel": cal_meta["weekLabel"],
                        "holiday": cal_meta["holiday"],
                        "username": username,
                    }
                    with self._cond:
                        self._last_today = {"raw_classes": classes, "view": today_view, "classes": classes}
                        self._view = dict(today_view)
                        self._emit_locked()
                    self._ensure_calendar_bg(self._session, self._semester_id, force_stats=True)
                    open_cls = next(iter(select_open_classes(classes)), None)
                    if open_cls:
                        code_lbl = open_cls.get("courseCode") or open_cls.get("courseName") or "Class"
                        room_lbl = open_cls.get("roomName") or "Campus"
                        self._set_tray(f"OPEN: {code_lbl} ({room_lbl})", "exclamationmark.circle.fill")
                    else:
                        _, now_hhmm, _, _ = get_kl_now()
                        nxt = next((c for c in classes if (c.get("startClassTime") or "") >= now_hhmm and not is_signed_in(c)), None)
                        tray_txt = (
                            f"Next: {nxt.get('courseCode') or 'Class'} at {nxt.get('startClassTime')}"
                            if nxt
                            else "No open attendance"
                        )
                        self._set_tray(tray_txt, "checkmark.circle")
                    self._start_watcher()
                    self._cleanup_legacy_bg_once()
                else:
                    msg = outcome.get("message") or "Connect to Student or Student-5G Wi-Fi in class."
                    ask_pin = _is_pin_error(msg)
                    self._show_error(
                        "PIN required" if ask_pin else "Sign-in failed",
                        msg,
                        ask_pin=ask_pin,
                        target_setting_id=target_setting_id,
                    )
                    if auto_triggered:
                        try:
                            self._notify_fn("PIN required" if ask_pin else "Auto check-in failed", msg)
                        except Exception:
                            pass
                        if self._on_restore_window is not None:
                            try:
                                self._on_restore_window()
                            except Exception:
                                pass
            except AuthError as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    self._session = None
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                )
                if auto_triggered and self._on_restore_window is not None:
                    try:
                        self._on_restore_window()
                    except Exception:
                        pass
            except Exception as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    self._session = None
                    today_iso_fb = get_kl_now()[0]
                    cached_today = self._schedule_cache.get(today_iso_fb)
                if not auto_triggered and isinstance(cached_today, dict):
                    fb_classes = list(cached_today.get("classes") or [])
                    date_lbl = _format_compact_date(today_iso_fb, today_iso_fb)
                    cal_meta = self._date_cal_meta(today_iso_fb, fb_classes)
                    ser_rows = []
                    for c in fb_classes:
                        row = _serialize_class(c, "today", day_offset=0)
                        row["canCheckin"] = False
                        if row.get("badge") == "Open":
                            row["badge"] = "Offline"
                            row["badgeTone"] = "warn"
                        ser_rows.append(row)
                    offline_view = {
                        "screen": "today",
                        "activeDay": "today",
                        "dayOffset": 0,
                        "kind": "offline_cached",
                        "offline": True,
                        "headline": "Offline · cached",
                        "course": None,
                        "classes": ser_rows,
                        "dateIso": today_iso_fb,
                        "dateLabel": date_lbl,
                        "weekLabel": cal_meta["weekLabel"],
                        "holiday": cal_meta["holiday"],
                        "username": username,
                    }
                    with self._cond:
                        self._last_today = {"raw_classes": fb_classes, "view": offline_view, "classes": fb_classes}
                        self._view = dict(offline_view)
                        self._emit_locked()
                    self._set_tray("Offline · cached schedule", "wifi.slash")
                    self._start_watcher()
                    return
                err_msg = str(exc)
                if wifi and not wifi.get("skipped") and not wifi.get("on_campus"):
                    reason = wifi.get("error") or "Connect to Student / Student-5G Wi-Fi"
                    err_msg = f"{reason}.\n\n{err_msg}"
                self._show_error("Connection error", err_msg)
                if auto_triggered and self._on_restore_window is not None:
                    try:
                        self._on_restore_window()
                    except Exception:
                        pass
            finally:
                with self._cond:
                    if req_id == self._active_req_id:
                        self._checkin_in_flight = False
                        self._cond.notify_all()
                        self._maybe_start_auto_restart_countdown_locked()

        threading.Thread(target=worker, daemon=True).start()

    def load_schedule_day(
        self,
        day_key: Optional[str] = None,
        *,
        day_offset: Optional[int] = None,
        force_refresh: bool = False,
    ) -> None:
        from .app import _auth_error_headline

        if day_offset is not None:
            try:
                delta = max(-14, min(14, int(day_offset)))
            except (TypeError, ValueError):
                delta = 0
        else:
            delta = -1 if day_key == "yesterday" else (1 if day_key == "tomorrow" else 0)
        key = _day_key_for_offset(delta)

        today_iso, _, _, _ = get_kl_now()
        if delta == 0 and not force_refresh:
            with self._cond:
                last_view = self._last_today.get("view")
                if isinstance(last_view, dict) and last_view.get("dateIso") == today_iso:
                    self._active_req_id += 1
                    self._checkin_in_flight = False
                    self._active_offset = 0
                    self._view = dict(last_view)
                    self._emit_locked()
                    return

        username, password = self._load_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)

        target_iso = offset_date_iso(today_iso, delta)
        date_label = _format_compact_date(target_iso, today_iso)

        with self._cond:
            self._active_offset = delta
            cached = self._schedule_cache.get(target_iso)
            if not force_refresh and cached is not None:
                self._active_req_id += 1
                self._checkin_in_flight = False
                classes = list(cached.get("classes") or [])
                cmeta = self._date_cal_meta(target_iso, classes)
                if delta == 0:
                    is_offline = bool(cached.get("offline"))
                    ser_rows = []
                    for c in classes:
                        row = _serialize_class(c, "today", day_offset=0)
                        if is_offline:
                            row["canCheckin"] = False
                            if row.get("badge") == "Open":
                                row["badge"] = "Offline"
                                row["badgeTone"] = "warn"
                        ser_rows.append(row)
                    today_view = {
                        "screen": "today",
                        "activeDay": "today",
                        "dayOffset": 0,
                        "kind": "offline_cached" if is_offline else "none_open",
                        "offline": is_offline,
                        "headline": "Offline · cached" if is_offline else _today_idle_status(classes),
                        "course": None,
                        "classes": ser_rows,
                        "dateIso": target_iso,
                        "dateLabel": date_label,
                        "weekLabel": cmeta["weekLabel"],
                        "holiday": cmeta["holiday"],
                        "username": username,
                    }
                    self._last_today = {"raw_classes": classes, "view": today_view, "classes": classes}
                    self._view = dict(today_view)
                else:
                    self._view = {
                        "screen": "schedule",
                        "activeDay": key,
                        "dayKey": key,
                        "dayOffset": delta,
                        "dateIso": target_iso,
                        "dateLabel": date_label,
                        "weekLabel": cmeta["weekLabel"],
                        "holiday": cmeta["holiday"],
                        "loading": False,
                        "classes": [_serialize_class(c, key, day_offset=delta) for c in classes],
                    }
                self._emit_locked()
                return

            self._active_req_id += 1
            self._checkin_in_flight = False
            req_id = self._active_req_id
            cur_session = self._session
            cur_sem = self._semester_id
            cmeta_init = self._date_cal_meta(target_iso)
            self._view = {
                "screen": "schedule",
                "activeDay": key,
                "dayKey": key,
                "dayOffset": delta,
                "dateIso": target_iso,
                "dateLabel": date_label,
                "weekLabel": cmeta_init["weekLabel"],
                "holiday": cmeta_init["holiday"],
                "loading": True,
                "classes": [],
            }
            self._emit_locked()

        def worker() -> None:
            try:
                res = self._fetch_date_fn(
                    username,
                    password,
                    date_iso=target_iso,
                    session=cur_session,
                    semester_id=cur_sem,
                )
                with self._cond:
                    if req_id != self._active_req_id or self._stop_event.is_set():
                        return
                    self._session = res.get("session")
                    self._semester_id = res.get("semester_id")
                    classes = list(res.get("classes") or [])
                    self._schedule_cache[target_iso] = {
                        "date_iso": target_iso,
                        "classes": classes,
                        "semester_id": self._semester_id,
                        "session": self._session,
                    }
                    cmeta = self._date_cal_meta(target_iso, classes)
                    if delta == 0:
                        prev_v = (self._last_today.get("view") or {}) if isinstance(self._last_today, dict) else {}
                        keep_banner = (
                            prev_v.get("dateIso") == target_iso
                            and prev_v.get("kind") in ("signed_in", "already_signed_in")
                        )
                        today_view = {
                            "screen": "today",
                            "activeDay": "today",
                            "dayOffset": 0,
                            "kind": prev_v.get("kind") if keep_banner else "none_open",
                            "headline": prev_v.get("headline") if keep_banner else _today_idle_status(classes),
                            "course": prev_v.get("course") if keep_banner else None,
                            "classes": [_serialize_class(c, "today", day_offset=0) for c in classes],
                            "dateIso": target_iso,
                            "dateLabel": date_label,
                            "weekLabel": cmeta["weekLabel"],
                            "holiday": cmeta["holiday"],
                            "username": username,
                        }
                        self._last_today = {"raw_classes": classes, "view": today_view, "classes": classes}
                        self._view = dict(today_view)
                    else:
                        self._view = {
                            "screen": "schedule",
                            "activeDay": key,
                            "dayKey": key,
                            "dayOffset": delta,
                            "dateIso": target_iso,
                            "dateLabel": date_label,
                            "weekLabel": cmeta["weekLabel"],
                            "holiday": cmeta["holiday"],
                            "loading": False,
                            "classes": [_serialize_class(c, key, day_offset=delta) for c in classes],
                        }
                    self._emit_locked()
                self._persist_offline_cache(username)
                self._ensure_calendar_bg(self._session, self._semester_id)
            except AuthError as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    self._session = None
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                )
            except Exception as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    fallback_day = self._schedule_cache.get(target_iso)
                    if isinstance(fallback_day, dict):
                        classes = list(fallback_day.get("classes") or [])
                        cmeta = self._date_cal_meta(target_iso, classes)
                        if delta == 0:
                            ser_rows = []
                            for c in classes:
                                row = _serialize_class(c, "today", day_offset=0)
                                row["canCheckin"] = False
                                if row.get("badge") == "Open":
                                    row["badge"] = "Offline"
                                    row["badgeTone"] = "warn"
                                ser_rows.append(row)
                            offline_view = {
                                "screen": "today",
                                "activeDay": "today",
                                "dayOffset": 0,
                                "kind": "offline_cached",
                                "offline": True,
                                "headline": "Offline · cached",
                                "course": None,
                                "classes": ser_rows,
                                "dateIso": target_iso,
                                "dateLabel": date_label,
                                "weekLabel": cmeta["weekLabel"],
                                "holiday": cmeta["holiday"],
                                "username": username,
                            }
                            self._last_today = {"raw_classes": classes, "view": offline_view, "classes": classes}
                            self._view = dict(offline_view)
                        else:
                            self._view = {
                                "screen": "schedule",
                                "activeDay": key,
                                "dayKey": key,
                                "dayOffset": delta,
                                "dateIso": target_iso,
                                "dateLabel": date_label,
                                "weekLabel": cmeta["weekLabel"],
                                "holiday": cmeta["holiday"],
                                "loading": False,
                                "offline": True,
                                "classes": [_serialize_class(c, key, day_offset=delta) for c in classes],
                            }
                        self._emit_locked()
                        return
                self._show_error("Schedule error", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def load_attendance_stats(self, *, force_refresh: bool = False) -> None:
        from .app import _auth_error_headline

        username, password = self._load_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)

        with self._cond:
            if not force_refresh and self._stats_cache is not None:
                self._active_req_id += 1
                self._checkin_in_flight = False
                cached = dict(self._stats_cache)
                self._view = {
                    "screen": "stats",
                    "activeDay": "stats",
                    "dayOffset": self._active_offset,
                    "weekLabel": self._current_week_label(),
                    "loading": False,
                    **cached,
                }
                self._emit_locked()
                return

            self._active_req_id += 1
            self._checkin_in_flight = False
            req_id = self._active_req_id
            cur_session = self._session
            cur_sem = self._semester_id
            self._view = {
                "screen": "stats",
                "activeDay": "stats",
                "dayOffset": self._active_offset,
                "weekLabel": self._current_week_label(),
                "loading": True,
                "semesterId": cur_sem or "",
                "thresholdPercent": 80,
                "overallRatePercent": None,
                "atRiskCount": 0,
                "courses": [],
            }
            self._emit_locked()

        def worker() -> None:
            try:
                res = self._fetch_stats_fn(
                    username,
                    password,
                    session=cur_session,
                    semester_id=cur_sem,
                )
                with self._cond:
                    if req_id != self._active_req_id or self._stop_event.is_set():
                        return
                    if res.get("session") is not None:
                        self._session = res.get("session")
                    if res.get("semesterId"):
                        self._semester_id = str(res["semesterId"])
                    payload = {
                        "semesterId": str(res.get("semesterId") or self._semester_id or ""),
                        "thresholdPercent": int(res.get("thresholdPercent") or 80),
                        "overallRatePercent": res.get("overallRatePercent"),
                        "atRiskCount": int(res.get("atRiskCount") or 0),
                        "courses": list(res.get("courses") or []),
                    }
                    self._stats_cache = dict(payload)
                    self._index_semester_classes_locked(res.get("semesterClasses"))
                    self._view = {
                        "screen": "stats",
                        "activeDay": "stats",
                        "dayOffset": self._active_offset,
                        "weekLabel": self._current_week_label(),
                        "loading": False,
                        **payload,
                    }
                    self._emit_locked()
                self._persist_offline_cache(username)
                self._ensure_calendar_bg(self._session, self._semester_id)
            except AuthError as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    self._session = None
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                )
            except Exception as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    if self._stats_cache is not None:
                        cached = dict(self._stats_cache)
                        self._view = {
                            "screen": "stats",
                            "activeDay": "stats",
                            "dayOffset": self._active_offset,
                            "weekLabel": self._current_week_label(),
                            "loading": False,
                            "offline": True,
                            **cached,
                        }
                        self._emit_locked()
                        return
                self._show_error("Stats error", str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def handle_action(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        action = str(payload.get("action") or "").strip()

        if action == "checkin":
            self.start_checkin(
                pin_code=str(payload.get("pinCode") or "").strip(),
                target_setting_id=str(payload.get("targetSettingId") or "").strip(),
            )
            return {"ok": True}

        if action == "load_stats":
            self.load_attendance_stats(force_refresh=bool(payload.get("forceRefresh", False)))
            return {"ok": True}

        if action == "load_day":
            raw_off = payload.get("dayOffset")
            self.load_schedule_day(
                str(payload.get("dayKey") or "today") if raw_off is None else None,
                day_offset=raw_off,
                force_refresh=bool(payload.get("forceRefresh", False)),
            )
            return {"ok": True}

        if action == "step_day":
            try:
                step = int(payload.get("delta") or 0)
            except (TypeError, ValueError):
                step = 0
            step = -1 if step < 0 else (1 if step > 0 else 0)
            if step != 0:
                self.load_schedule_day(day_offset=self._active_offset + step)
            return {"ok": True}

        if action == "open_portal":
            try:
                self._open_url_fn(PORTAL_ATTENDANCE_URL)
            except Exception:
                return {"ok": False, "error": "Could not open browser"}
            return {"ok": True}

        if action == "login_save":
            u = str(payload.get("username") or "").strip().upper()
            p = str(payload.get("password") or "")
            if not u or not p:
                with self._cond:
                    if self._view.get("screen") == "login":
                        self._view["error"] = "Enter Student ID and password."
                        self._emit_locked()
                return {"ok": False, "error": "Enter Student ID and password."}
            self._save_creds(u, p)
            self._refresh_account_cache()
            with self._cond:
                self._previous_view = None
                self._previous_offset = 0
                self._previous_user = ""
                self._auto_checked_ids.clear()
                self._session = None
                self._semester_id = None
                self._schedule_cache.clear()
                self._stats_cache = None
                self._calendar_cache = None
                self._prewarm_running = False
                self._hydrated_user = ""
                self._last_today.clear()
            self._hydrate_offline_cache(u)
            self.start_checkin()
            return {"ok": True}

        if action == "update_password":
            u = str(payload.get("username") or "").strip().upper()
            p = str(payload.get("password") or "")
            if not u or not p:
                return {"ok": False, "error": "Enter password."}
            self._save_creds(u, p)
            self._refresh_account_cache()
            with self._cond:
                self._previous_view = None
                self._previous_offset = 0
                self._previous_user = ""
                self._auto_checked_ids.clear()
                self._session = None
                self._semester_id = None
                self._schedule_cache.clear()
                self._stats_cache = None
                self._calendar_cache = None
                self._prewarm_running = False
                self._hydrated_user = ""
                self._last_today.clear()
            self._hydrate_offline_cache(u)
            self.start_checkin()
            return {"ok": True}

        if action == "switch_account_open":
            saved_u, _ = self._refresh_account_cache()
            prefill = str(payload.get("prefillUser") or "").strip().upper()
            focus_pw = bool(payload.get("focusPassword", False))
            with self._cond:
                can_back = bool(saved_u) and (
                    self._view.get("screen") != "login" or self._previous_view is not None
                )
            self.show_login(
                previous_user=saved_u,
                prefill_user=prefill,
                focus_password=focus_pw,
                allow_back=can_back,
                chooser_mode=not bool(prefill),
            )
            return {"ok": True}

        if action == "cancel_account_switch":
            with self._cond:
                prev = dict(self._previous_view) if isinstance(self._previous_view, dict) else None
                prev_offset = self._previous_offset
                prev_user = self._previous_user
                cur_user = self._active_user_cache
                self._previous_view = None
                self._previous_offset = 0
                self._previous_user = ""
                restored = False
                if (
                    prev is not None
                    and prev.get("screen") not in (None, "login", "loading")
                    and (not prev_user or prev_user == cur_user)
                ):
                    self._view = prev
                    self._active_offset = prev_offset
                    self._emit_locked()
                    restored = True
            if restored:
                is_err = prev is not None and prev.get("screen") == "error"
                if not (is_err and (prev.get("isAuthError") or prev.get("askPin"))):
                    self._start_watcher(seed_open=True)
                return {"ok": True}
            u, p = self._refresh_account_cache()
            if u and p:
                self.start_checkin()
            return {"ok": True}

        if action == "use_saved_account":
            acct = str(payload.get("username") or "").strip().upper()
            if acct:
                res = self._switch_account(acct)
                cur_u, cur_p = self._refresh_account_cache()
                if isinstance(res, tuple) and len(res) == 2:
                    ok_switch = bool(res[0] and res[1])
                else:
                    ok_switch = bool(str(cur_u or "").strip().upper() == acct and cur_p)
                if not ok_switch:
                    with self._cond:
                        had_prev = self._previous_view is not None
                    self.show_login(
                        prefill_user=acct,
                        focus_password=True,
                        error="Saved credentials could not be unlocked — re-enter password.",
                        allow_back=had_prev,
                    )
                    return {"ok": False, "error": "Saved credentials could not be unlocked"}
                with self._cond:
                    self._previous_view = None
                    self._previous_offset = 0
                    self._previous_user = ""
                    self._auto_checked_ids.clear()
                    self._session = None
                    self._semester_id = None
                    self._schedule_cache.clear()
                    self._stats_cache = None
                    self._calendar_cache = None
                    self._prewarm_running = False
                    self._hydrated_user = ""
                    self._last_today.clear()
                self._hydrate_offline_cache(acct)
                self.start_checkin()
                return {"ok": True}
            return {"ok": False, "error": "Missing account"}

        if action == "forget_account":
            acct = str(payload.get("username") or "").strip().upper()
            if acct:
                with self._cond:
                    prev_user = self._previous_user
                    had_prev = self._previous_view is not None
                self._remove_account(acct)
                try:
                    self._clear_schedule_cache(acct)
                except Exception:
                    pass
                saved_u, _ = self._refresh_account_cache()
                remaining = list(self._saved_accounts_cache)
                if not remaining:
                    self._stop_watcher()
                    if self._enable_bg and is_background_watch_installed():
                        threading.Thread(target=disable_background_watch, daemon=True).start()
                    self.show_login(allow_back=False, chooser_mode=False)
                else:
                    keep_back = bool(had_prev and prev_user and prev_user != acct and prev_user in remaining)
                    self.show_login(
                        previous_user=prev_user if keep_back else saved_u,
                        allow_back=keep_back,
                        chooser_mode=True,
                    )
                return {"ok": True}
            return {"ok": False, "error": "Missing account"}

        if action == "set_pref":
            key = str(payload.get("key") or "")
            if key in ("refresh_wifi", "auto_checkin_ap", "auto_update"):
                default_val = key in ("refresh_wifi", "auto_update")
                with self._cond:
                    self._prefs[key] = bool(payload.get("value", default_val))
                    self._save_prefs(self._prefs)
                    self._emit_locked()
                return {"ok": True}
            return {"ok": False, "error": "Unsupported preference"}

        if action == "apply_update":
            return self._start_update_worker(auto_mode=False)

        if action == "cancel_auto_restart":
            with self._cond:
                self._auto_restart_canceled = True
                self._auto_restart_seq += 1
                if self._update_view is not None and self._staged_update is not None:
                    ver = str(self._update_view.get("version") or self._staged_update.get("version") or "").lstrip("vV")
                    self._update_view.update(
                        {
                            "state": "staged",
                            "phase": "staged",
                            "progress": 1.0,
                            "indeterminate": False,
                            "speedBps": 0,
                            "countdownSec": 0,
                            "headline": f"v{ver} ready" if ver else "Update ready",
                            "note": "Will install automatically when you quit",
                        }
                    )
                    self._emit_locked()
            return {"ok": True}

        if action == "dismiss_update":
            with self._cond:
                if self._update_view is not None:
                    ver = str(self._update_view.get("version") or "").lstrip("vV")
                    if ver:
                        self._dismissed_update_ver = ver
                self._auto_restart_canceled = True
                self._auto_restart_seq += 1
                self._update_view = None
                self._emit_locked()
            return {"ok": True}

        if action == "install_to_apps":
            with self._cond:
                if self._install_prompt is None:
                    return {"ok": False, "error": "No install action available"}
                if self._install_prompt.get("state") in ("installing", "restarting"):
                    return {"ok": True}
                self._install_prompt["state"] = "installing"
                self._install_prompt["note"] = "Installing and setting up shortcuts…"
                self._install_prompt["error"] = ""
                self._emit_locked()

            def run_move() -> None:
                try:
                    res = self._install_move_fn()
                    st = str(res.get("status") or "")
                    with self._cond:
                        if st == "restarting":
                            self._auto_restart_seq += 1
                            if self._staged_update is not None and not self._staged_committed:
                                try:
                                    cleanup_staged_update(self._staged_update)
                                except Exception:
                                    pass
                            self._staged_update = None
                            self._staged_committed = True
                        if self._install_prompt is not None:
                            if st == "restarting":
                                self._install_prompt["state"] = "restarting"
                                self._install_prompt["headline"] = "Installed"
                                self._install_prompt["note"] = str(res.get("message") or "Reopening Attendance…")
                            else:
                                self._install_prompt = None
                            self._emit_locked()
                    if st == "restarting" and self._on_quit is not None:
                        threading.Timer(0.45, self._on_quit).start()
                except Exception as exc:
                    with self._cond:
                        if self._install_prompt is not None:
                            self._install_prompt["state"] = "error"
                            self._install_prompt["note"] = str(exc) or "Could not move app."
                            self._install_prompt["error"] = str(exc)
                            self._emit_locked()

            threading.Thread(target=run_move, daemon=True).start()
            return {"ok": True}

        if action == "dismiss_install_prompt":
            with self._cond:
                self._install_prompt = None
                self._prefs["dismiss_install_prompt"] = True
                try:
                    self._save_prefs(self._prefs)
                except Exception:
                    pass
                self._emit_locked()
            return {"ok": True}

        if action == "set_visibility":
            self.set_window_visible(bool(payload.get("visible", True)))
            return {"ok": True}

        if action == "request_location":
            if sys.platform == "darwin":
                if self._on_request_location is not None:
                    try:
                        self._on_request_location()
                    except Exception:
                        pass
                else:
                    threading.Thread(target=request_macos_location_access, daemon=True).start()
            return {"ok": True}

        if action == "window_drag":
            if self._on_window_drag is not None:
                try:
                    self._on_window_drag()
                except Exception:
                    pass
            return {"ok": True}

        if action == "quit":
            if self._on_quit is not None:
                threading.Thread(target=self._on_quit, daemon=True).start()
            return {"ok": True}

        return {"ok": False, "error": f"Unknown action: {action}"}


class _BridgeHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class DesktopBridgeServer:
    """Loopback-only authenticated HTTP + SSE server serving desktop.html & /api/*."""

    def __init__(self, controller: DesktopController, *, html_path: Optional[Path] = None) -> None:
        self.controller = controller
        self.token = secrets.token_urlsafe(24)
        self._html_path = html_path or _resource_path("xmum_attendance/ui_assets/desktop.html")
        self._icon_path = _resource_path("assets/icon-180.png")
        if not self._icon_path.is_file():
            self._icon_path = _resource_path("assets/icon.png")
        self._server: Optional[_BridgeHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={urllib.parse.quote(self.token)}"

    def start(self) -> str:
        bridge = self
        cached_html = self._html_path.read_text(encoding="utf-8")
        cached_icon: Optional[bytes] = self._icon_path.read_bytes() if self._icon_path.is_file() else None

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30.0

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _check_token(self, query_token: str = "") -> bool:
                hdr = str(self.headers.get("X-XMUM-Token") or "")
                cand = hdr or query_token
                return bool(cand) and hmac.compare_digest(cand, bridge.token)

            def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none';",
                )
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status: int, obj: Any) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, "application/json; charset=utf-8", raw)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                q_tok = (qs.get("token") or [""])[0]

                if parsed.path == "/assets/icon.png":
                    if cached_icon is not None:
                        self._send_bytes(200, "image/png", cached_icon)
                    else:
                        self._send_bytes(404, "text/plain", b"not found")
                    return

                if not self._check_token(q_tok):
                    self._send_json(403, {"error": "forbidden"})
                    return

                if parsed.path in ("/", "/index.html"):
                    boot = json.dumps({"token": bridge.token, "initialState": bridge.controller.get_state()}, ensure_ascii=False)
                    # Safe JSON-in-script escaping for '</'
                    boot_safe = boot.replace("</", "<\\/")
                    rendered = cached_html.replace("__XMUM_BOOT_JSON__", boot_safe)
                    self._send_bytes(200, "text/html; charset=utf-8", rendered.encode("utf-8"))
                    return

                if parsed.path == "/api/state":
                    self._send_json(200, bridge.controller.get_state())
                    return

                if parsed.path == "/api/events":
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        state = bridge.controller.get_state()
                        last_seq = int(state.get("seq") or 0)
                        first_chunk = f"data: {json.dumps(state, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(first_chunk)
                        self.wfile.flush()
                        while not bridge.controller._stop_event.is_set():
                            nxt = bridge.controller.wait_for_change(last_seq, timeout=15.0)
                            if bridge.controller._stop_event.is_set():
                                break
                            if nxt is None:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                continue
                            last_seq = int(nxt.get("seq") or last_seq)
                            chunk = f"data: {json.dumps(nxt, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except Exception:
                        pass
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != "/api/action":
                    self.close_connection = True
                    self._send_json(404, {"error": "not_found"})
                    return
                origin = str(self.headers.get("Origin") or "").strip()
                expected_origin = f"http://127.0.0.1:{bridge.port}"
                if origin and origin != expected_origin:
                    self.close_connection = True
                    self._send_json(403, {"error": "invalid_origin"})
                    return
                if not self._check_token():
                    self.close_connection = True
                    self._send_json(403, {"error": "forbidden"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > 16384:
                    self.close_connection = True
                    self._send_json(400, {"error": "invalid_payload_size"})
                    return
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("object required")
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                res = bridge.controller.handle_action(body)
                self._send_json(200 if res.get("ok") else 400, res)

        srv = _BridgeHTTPServer(("127.0.0.1", 0), Handler)
        self._server = srv
        self.port = int(srv.server_address[1])
        self._thread = threading.Thread(target=srv.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        self.controller.shutdown()
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
