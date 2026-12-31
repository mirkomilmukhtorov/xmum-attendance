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
    ACAD_BASE_URL,
    PORTAL_ATTENDANCE_URL,
    AuthError,
    HttpTransport,
    build_course_sessions,
    build_week_schedule,
    classify_class_badge,
    close_session,
    fetch_academic_calendar,
    fetch_attendance_summary,
    fetch_classes_for_date,
    fetch_current_semester,
    fetch_daily_classes,
    get_date_calendar_info,
    get_kl_now,
    get_status_code,
    is_closed_or_ended_error,
    is_open_for_student,
    is_signed_in,
    offset_date_iso,
    restore_portal_session,
    select_hud_target_room,
    select_open_classes,
    serialize_portal_session,
    summarize_today_status,
)
from .credentials import (
    clear_credentials,
    clear_portal_session,
    clear_schedule_cache,
    has_custom_wifi_password,
    list_saved_accounts,
    load_credentials,
    load_portal_session,
    load_prefs,
    load_schedule_cache,
    load_wifi_password,
    remove_saved_account,
    save_credentials,
    save_portal_session,
    save_prefs,
    save_schedule_cache,
    save_wifi_password,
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
from ._platform import is_campus_ssid, parse_hhmm_minutes, resource_path as _resource_path
from .srun import ensure_srun_portal_login
from .wifi import detect_open_campus_wifi, save_last_wifi_user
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
    if not is_campus_ssid((info or {}).get("ssid")):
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
    return summarize_today_status(classes or [])


def _serialize_class(cls: Dict[str, Any], day_key: str, *, day_offset: Optional[int] = None) -> Dict[str, Any]:
    if day_offset is None:
        day_offset = -1 if day_key == "yesterday" else (1 if day_key == "tomorrow" else 0)
    badge, tone, open_now = classify_class_badge(cls, day_offset)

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
        "attendanceMethod": str(cls.get("attendanceMethod") or ""),
        "requiresPin": str(cls.get("attendanceMethod") or "") == "2",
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
        on_tray_details: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_restore_window: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        on_request_location: Optional[Callable[[], None]] = None,
        checkin_runner: Optional[Callable[..., Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]] = None,
        fetch_date_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        fetch_stats_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        fetch_calendar_fn: Callable[..., Dict[str, Any]] = fetch_academic_calendar,
        load_creds_fn: Callable[[], Tuple[str, str]] = load_credentials,
        save_creds_fn: Callable[[str, str], Any] = save_credentials,
        load_wifi_pw_fn: Optional[Callable[[str, str], str]] = None,
        save_wifi_pw_fn: Optional[Callable[[str, str], Any]] = None,
        has_wifi_pw_fn: Optional[Callable[[str], bool]] = None,
        list_accounts_fn: Callable[[], List[str]] = list_saved_accounts,
        switch_account_fn: Callable[[str], Any] = switch_saved_account,
        remove_account_fn: Callable[[str], Any] = remove_saved_account,
        clear_creds_fn: Callable[[], Any] = clear_credentials,
        load_prefs_fn: Callable[[], Dict[str, Any]] = load_prefs,
        save_prefs_fn: Callable[[Dict[str, Any]], Any] = save_prefs,
        load_schedule_cache_fn: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        save_schedule_cache_fn: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        clear_schedule_cache_fn: Optional[Callable[[Optional[str]], Any]] = None,
        load_session_cache_fn: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        save_session_cache_fn: Optional[Callable[..., Any]] = None,
        clear_session_cache_fn: Optional[Callable[[Optional[str]], Any]] = None,
        wifi_info_fn: Callable[[], Dict[str, Any]] = get_current_wifi_info,
        wifi_observer_cls: Optional[Any] = None,
        srun_login_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        detect_open_wifi_fn: Optional[Callable[..., Tuple[bool, str, str]]] = None,
        srun_cooldown_sec: float = 3.0,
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
        startup_update_timeout: float = 2.0,
        heartbeat_fn: Callable[..., Any] = send_active_heartbeat,
        notify_fn: Callable[[str, str], Any] = send_notification,
        open_url_fn: Callable[[str], Any] = webbrowser.open,
        watcher_cls: Any = AttendanceWatcher,
        enable_background_threads: bool = True,
    ) -> None:
        self.args = args
        self._on_tray_status = on_tray_status
        self._on_tray_details = on_tray_details
        self._on_restore_window = on_restore_window
        self._on_quit = on_quit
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
        use_default_wifi_store = load_creds_fn is load_credentials and save_creds_fn is save_credentials
        self._load_wifi_pw = (
            load_wifi_pw_fn
            if load_wifi_pw_fn is not None
            else (load_wifi_password if use_default_wifi_store else (lambda _u, cas_p="": cas_p))
        )
        self._save_wifi_pw = (
            save_wifi_pw_fn
            if save_wifi_pw_fn is not None
            else (save_wifi_password if use_default_wifi_store else (lambda _u, _wp: True))
        )
        self._has_wifi_pw = (
            has_wifi_pw_fn
            if has_wifi_pw_fn is not None
            else (
                has_custom_wifi_password
                if use_default_wifi_store
                else (lambda u: bool(self._load_wifi_pw(u, "")) if load_wifi_pw_fn is not None else False)
            )
        )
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
        self._load_session_cache = (
            load_session_cache_fn
            if load_session_cache_fn is not None
            else (load_portal_session if enable_background_threads else (lambda _u: None))
        )
        self._save_session_cache = (
            save_session_cache_fn
            if save_session_cache_fn is not None
            else (save_portal_session if enable_background_threads else (lambda _u, _p, **_kw: None))
        )
        self._clear_session_cache = (
            clear_session_cache_fn
            if clear_session_cache_fn is not None
            else (clear_portal_session if enable_background_threads else (lambda _u=None: None))
        )
        self._custom_session_cache = (
            load_session_cache_fn is not None
            or save_session_cache_fn is not None
            or clear_session_cache_fn is not None
        )
        self._wifi_info_fn = wifi_info_fn
        self._wifi_observer_cls = (
            wifi_observer_cls
            if wifi_observer_cls is not None
            else (MacOSWifiObserver if (enable_background_threads and sys.platform == "darwin") else None)
        )
        self._wifi_observer: Optional[Any] = None
        self._srun_login_fn = (
            srun_login_fn
            if srun_login_fn is not None
            else (ensure_srun_portal_login if enable_background_threads else None)
        )
        self._custom_srun_fn = srun_login_fn is not None
        self._detect_open_wifi_fn = detect_open_wifi_fn or detect_open_campus_wifi
        self._srun_cooldown_sec = max(0.0, float(srun_cooldown_sec))
        self._srun_lock = threading.Lock()
        self._srun_auth_failed_creds: Optional[Tuple[str, str]] = None
        self._srun_last_attempt_at: float = 0.0
        self._srun_last_ok_key: Tuple[str, str] = ("", "")
        self._srun_last_ok_at: float = 0.0
        self._wifi_auth_needed: bool = False
        self._wifi_auth_error: str = ""
        self._wifi_pw_cache: Dict[str, str] = {}
        self._has_wifi_pw_cache: Dict[str, bool] = {}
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
        self._startup_update_timeout = max(0.2, float(startup_update_timeout))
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
        self._semester_saved_at: float = 0.0
        self._cached_open_class: Optional[Dict[str, Any]] = None
        self._last_saved_session_sig: Tuple[str, str, str, str] = ("", "", "", "")
        self._creds_cache: Tuple[str, str] = ("", "")
        self._prewarmed_transport: Optional[HttpTransport] = None
        self._schedule_cache: Dict[str, Dict[str, Any]] = {}
        self._stats_cache: Optional[Dict[str, Any]] = None
        self._calendar_cache: Optional[Dict[str, Any]] = None
        self._hydrated_user: str = ""
        self._prewarm_running: bool = False
        self._prewarm_seq: int = 0
        self._last_today: Dict[str, Any] = {}
        self._active_user_cache: str = ""
        self._saved_accounts_cache: List[str] = []
        self._active_req_id = 0
        self._active_offset = 0
        self._active_week_offset = 0
        self._auto_checked_ids: set[str] = set()
        self._reminded_class_keys: set[str] = set()
        self._last_tray_status: str = "XMUM Attendance"
        self._last_tray_symbol: str = "checkmark.circle"
        self._watcher: Optional[Any] = None
        self._bg_watch_cleaned = False
        self._update_raw: Optional[Dict[str, Any]] = None
        self._staged_update: Optional[Dict[str, Any]] = None
        self._staged_committed: bool = False
        self._auto_restart_canceled: bool = False
        self._auto_restart_seq: int = 0
        self._dismissed_update_ver: str = ""
        self._startup_update_gate: bool = False
        self._checkin_in_flight: bool = False
        self._wifi_cond = threading.Condition()
        self._window_visible: bool = True
        self._wifi_refresh_seq: int = 0
        self._wifi_event_seq: int = 0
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

    def _format_minutes_delta(self, mins: int) -> str:
        m = max(1, int(mins))
        h, rem = divmod(m, 60)
        if h > 0 and rem > 0:
            return f"{h}h {rem}m"
        if h > 0:
            return f"{h}h"
        return f"{rem}m"

    def _build_tray_details(
        self,
        *,
        status_override: Optional[str] = None,
        symbol_override: Optional[str] = None,
        now_tuple: Optional[Tuple[str, str, int, int]] = None,
    ) -> Dict[str, Any]:
        today_iso, now_hhmm, _, _ = now_tuple or get_kl_now()
        now_m = parse_hhmm_minutes(now_hhmm)
        with self._cond:
            status_txt = status_override if status_override is not None else self._last_tray_status
            symbol_txt = symbol_override if symbol_override is not None else self._last_tray_symbol
            last_view = self._last_today.get("view") or {}
            if last_view.get("dateIso") == today_iso and self._last_today.get("raw_classes") is not None:
                classes = list(self._last_today.get("raw_classes") or [])
            else:
                cached = self._schedule_cache.get(today_iso)
                classes = list(cached.get("classes") or []) if isinstance(cached, dict) else []
            stats_snap = dict(self._stats_cache) if isinstance(self._stats_cache, dict) else None

        open_list = select_open_classes(classes, today_iso=today_iso, now_hhmm=now_hhmm)
        next_line = ""
        if open_list:
            c0 = open_list[0]
            code0 = str(c0.get("courseCode") or c0.get("courseName") or "Class").strip()
            room0 = str(c0.get("roomName") or "Campus").strip() or "Campus"
            next_line = f"OPEN now: {code0} · {room0}"
        else:
            upcoming_pair: Optional[Tuple[int, Dict[str, Any]]] = None
            live_signed: Optional[Dict[str, Any]] = None
            for c in classes:
                s_m = parse_hhmm_minutes(c.get("startClassTime") or c.get("startTime") or "")
                e_m = parse_hhmm_minutes(c.get("endClassTime") or c.get("endTime") or "")
                if now_m is not None and s_m is not None and s_m > now_m and not is_signed_in(c) and get_status_code(c) != "2":
                    diff = s_m - now_m
                    if upcoming_pair is None or diff < upcoming_pair[0]:
                        upcoming_pair = (diff, c)
                elif now_m is not None and s_m is not None and e_m is not None and s_m <= now_m <= e_m and is_signed_in(c):
                    live_signed = c
            if upcoming_pair is not None:
                diff_m, nxt = upcoming_pair
                code_n = str(nxt.get("courseCode") or nxt.get("courseName") or "Class").strip()
                room_n = str(nxt.get("roomName") or "Campus").strip() or "Campus"
                start_n = str(nxt.get("startClassTime") or "").strip()[:5]
                next_line = f"Next: {code_n} · {start_n} ({room_n}, in {self._format_minutes_delta(diff_m)})"
            elif live_signed is not None:
                code_l = str(live_signed.get("courseCode") or live_signed.get("courseName") or "Class").strip()
                room_l = str(live_signed.get("roomName") or "Campus").strip() or "Campus"
                next_line = f"In class: {code_l} · {room_l} (Signed in)"
            elif classes:
                next_line = "No more classes today"
            else:
                next_line = "No classes today"

        stats_line = ""
        if stats_snap is not None and stats_snap.get("overallRatePercent") is not None:
            avg = stats_snap.get("overallRatePercent")
            risk = int(stats_snap.get("atRiskCount") or 0)
            tail = f"{risk} at risk" if risk > 0 else "All safe"
            stats_line = f"Stats: {avg}% avg · {tail}"

        return {
            "status": status_txt,
            "symbol": symbol_txt,
            "nextClass": next_line,
            "statsSummary": stats_line,
            "hasOpen": bool(open_list),
        }

    def _emit_tray_details(
        self,
        *,
        status_override: Optional[str] = None,
        symbol_override: Optional[str] = None,
    ) -> None:
        if self._on_tray_details is None:
            return
        try:
            details = self._build_tray_details(
                status_override=status_override,
                symbol_override=symbol_override,
            )
            self._on_tray_details(details)
        except Exception:
            pass

    def _set_tray(self, text: str, symbol: str) -> None:
        with self._cond:
            self._last_tray_status = text
            self._last_tray_symbol = symbol
        if self._on_tray_status is not None:
            try:
                self._on_tray_status(text, symbol)
            except Exception:
                pass
        self._emit_tray_details(status_override=text, symbol_override=symbol)

    def _refresh_account_cache(self) -> Tuple[str, str]:
        try:
            u, p = self._load_creds()
        except Exception:
            u, p = "", ""
        try:
            saved = list(self._list_accounts())
        except Exception:
            saved = []
        clean_u = str(u or "")
        clean_p = str(p or "")
        with self._cond:
            self._active_user_cache = clean_u
            self._creds_cache = (clean_u, clean_p) if (clean_u and clean_p) else ("", "")
            self._saved_accounts_cache = saved
        return clean_u, clean_p

    def _get_active_creds(self) -> Tuple[str, str]:
        """Return active (username, password), reusing in-memory cache on macOS Keychain to skip subprocesses."""
        if self._load_creds is load_credentials:
            with self._cond:
                cu, cp = self._creds_cache
            if cu and cp:
                return cu, cp
        try:
            u, p = self._load_creds()
        except Exception:
            return "", ""
        clean_u, clean_p = str(u or ""), str(p or "")
        if self._load_creds is load_credentials and clean_u and clean_p:
            with self._cond:
                self._creds_cache = (clean_u, clean_p)
                self._active_user_cache = clean_u
        return clean_u, clean_p

    def _hydrate_portal_session(self, username: str) -> bool:
        """Restore persisted encrypted portal session + semester_id and pre-warm TLS to acad.xmu.edu.my."""
        user = str(username or "").strip().upper()
        if not user:
            return False
        today_iso = get_kl_now()[0]
        try:
            if self._load_session_cache is load_portal_session or _supports_kwarg(self._load_session_cache, "today_iso"):
                cached = self._load_session_cache(user, today_iso=today_iso)
            else:
                cached = self._load_session_cache(user)
        except Exception:
            cached = None
        if not isinstance(cached, dict):
            return False
        restored_sess: Optional[Dict[str, Any]] = None
        if cached.get("session_valid"):
            with self._cond:
                need_sess = self._session is None
                prewarmed = self._prewarmed_transport
                if need_sess and prewarmed is not None:
                    self._prewarmed_transport = None
                else:
                    prewarmed = None
            if need_sess:
                restored_sess = restore_portal_session(cached, prewarm=(self._enable_bg and prewarmed is None))
                if restored_sess is not None and prewarmed is not None:
                    old_tr = restored_sess.get("transport")
                    raw_cookies = cached.get("cookies")
                    if isinstance(raw_cookies, list):
                        prewarmed.import_cookies(raw_cookies)
                    restored_sess["transport"] = prewarmed
                    if old_tr is not None and hasattr(old_tr, "close"):
                        try:
                            old_tr.close()
                        except Exception:
                            pass
        cached_open = cached.get("open_class")
        if isinstance(cached_open, dict) and cached_open.get("settingId") and not is_open_for_student(cached_open, today_iso=today_iso):
            cached_open = None
        with self._cond:
            changed = False
            if not self._semester_id and cached.get("semester_id"):
                self._semester_id = str(cached["semester_id"])
                self._semester_saved_at = float(cached.get("semester_saved_at") or 0.0)
                changed = True
            if restored_sess is not None and self._session is None:
                self._session = restored_sess
                self._cached_open_class = dict(cached_open) if isinstance(cached_open, dict) else None
                self._last_saved_session_sig = (
                    user,
                    str(restored_sess.get("auth_token") or ""),
                    str(self._semester_id or ""),
                    str((cached_open or {}).get("settingId") or ""),
                )
                changed = True
            elif restored_sess is not None:
                close_session(restored_sess)
            return changed

    def _persist_portal_session(
        self,
        username: str,
        session: Optional[Dict[str, Any]],
        semester_id: Optional[str],
        *,
        classes: Optional[List[Dict[str, Any]]] = None,
        clear_open: bool = False,
    ) -> None:
        user = str(username or "").strip().upper()
        if not user or not isinstance(session, dict):
            return
        if not self._custom_session_cache and not isinstance(session.get("transport"), HttpTransport):
            return
        ser = serialize_portal_session(session, semester_id=str(semester_id or ""))
        if not ser:
            return
        open_cls: Optional[Dict[str, Any]] = None
        if not clear_open and classes:
            open_list = select_open_classes(classes)
            if open_list:
                open_cls = dict(open_list[0])
        open_tag = "__CLEAR__" if clear_open else str((open_cls or {}).get("settingId") or "")
        sig = (user, str(ser.get("auth_token") or ""), str(semester_id or ""), open_tag)
        with self._cond:
            if sig == self._last_saved_session_sig:
                return
            self._last_saved_session_sig = sig
            self._semester_saved_at = time.time()

        def _write() -> None:
            try:
                if self._save_session_cache is save_portal_session or _supports_kwarg(self._save_session_cache, "open_class"):
                    self._save_session_cache(
                        user,
                        ser,
                        semester_id=str(semester_id or ""),
                        open_class=open_cls,
                        clear_open_class=clear_open,
                    )
                else:
                    self._save_session_cache(user, ser, semester_id=str(semester_id or ""))
            except Exception:
                pass

        if self._enable_bg:
            threading.Thread(target=_write, daemon=True).start()
        else:
            _write()

    def _campus_ssid_hint(self) -> str:
        with self._cond:
            chip = dict(self._wifi_chip)
        if chip.get("state") != "campus":
            return ""
        raw_lbl = str(chip.get("label") or "").split("·", 1)[0].strip()
        return raw_lbl if is_campus_ssid(raw_lbl) else ""

    def _build_prefetched_from_cache_locked(
        self,
        today_iso: str,
        *,
        target_setting_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Reuse a fresh (<5 min) live schedule + warm session for direct 1-POST check-in."""
        if self._session is None or not self._semester_id:
            return None
        cached = self._schedule_cache.get(today_iso)
        if not isinstance(cached, dict) or cached.get("offline") or cached.get("prewarmed"):
            return None
        fetched_at = float(cached.get("fetched_at") or 0.0)
        if fetched_at <= 0.0 or (time.monotonic() - fetched_at) > 300.0:
            return None
        rows = list(cached.get("classes") or [])
        if not rows:
            return None
        if not select_open_classes(rows, today_iso=today_iso, target_setting_id=target_setting_id or None):
            return None
        return {
            "status": "status_only",
            "date_iso": today_iso,
            "semester_id": self._semester_id,
            "classes": rows,
            "session": self._session,
        }

    def _get_active_wifi_password(self, username: str, cas_password: str) -> str:
        clean_u = str(username or "").strip().upper()
        if not clean_u:
            return cas_password
        if self._load_wifi_pw is load_wifi_password:
            with self._cond:
                if clean_u in self._wifi_pw_cache:
                    cached = self._wifi_pw_cache[clean_u]
                    return cached or cas_password
        try:
            wp = str(self._load_wifi_pw(clean_u, cas_password) or "")
        except Exception:
            wp = ""
        if self._load_wifi_pw is load_wifi_password:
            custom = "" if wp == cas_password else wp
            with self._cond:
                self._wifi_pw_cache[clean_u] = custom
                self._has_wifi_pw_cache[clean_u] = bool(custom)
        return wp or cas_password

    def _has_custom_wifi_pw_for(self, username: str) -> bool:
        clean_u = str(username or "").strip().upper()
        if not clean_u:
            return False
        if self._has_wifi_pw is has_custom_wifi_password:
            with self._cond:
                if clean_u in self._has_wifi_pw_cache:
                    return self._has_wifi_pw_cache[clean_u]
        try:
            val = bool(self._has_wifi_pw(clean_u))
        except Exception:
            val = False
        if self._has_wifi_pw is has_custom_wifi_password:
            with self._cond:
                self._has_wifi_pw_cache[clean_u] = val
        return val

    def _invalidate_wifi_pw_cache(self, username: Optional[str] = None) -> None:
        clean_u = str(username or "").strip().upper()
        with self._cond:
            if clean_u:
                self._wifi_pw_cache.pop(clean_u, None)
                self._has_wifi_pw_cache.pop(clean_u, None)
            else:
                self._wifi_pw_cache.clear()
                self._has_wifi_pw_cache.clear()

    def get_state(self) -> Dict[str, Any]:
        active_u = self._active_user_cache
        has_wifi_pw = self._has_custom_wifi_pw_for(active_u) if active_u else False
        with self._cond:
            return {
                "seq": self._seq,
                "version": __version__,
                "platform": sys.platform,
                "hudEnabled": self.hud_enabled,
                "prefs": {
                    "refresh_wifi": bool(self._prefs.get("refresh_wifi", True)),
                    "auto_checkin_ap": bool(self._prefs.get("auto_checkin_ap", False)),
                    "class_reminders": bool(self._prefs.get("class_reminders", True)),
                },
                "activeUser": self._active_user_cache,
                "savedAccounts": list(self._saved_accounts_cache),
                "hasWifiPassword": has_wifi_pw,
                "wifiAuthNeeded": self._wifi_auth_needed,
                "wifiAuthError": self._wifi_auth_error,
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
        with self._cond:
            already_auto = sid in self._auto_checked_ids
        if auto_on and room and sid and not already_auto:
            try:
                ap_res = self._check_ap_fn(room, sync_enabled=self._sync_on)
            except Exception:
                ap_res = {}
            if isinstance(ap_res, dict) and ap_res.get("status") == "matched":
                today_iso = get_kl_now()[0]
                prefetched_auto: Optional[Dict[str, Any]] = None
                with self._cond:
                    scr = self._view.get("screen")
                    if (
                        self._stop_event.is_set()
                        or self._checkin_in_flight
                        or scr == "login"
                        or (scr == "error" and (self._view.get("askPin") or self._view.get("isAuthError")))
                        or sid in self._auto_checked_ids
                    ):
                        return "noop"
                    self._auto_checked_ids.add(sid)
                    w = self._watcher
                    w_sess = getattr(w, "_session", None) if w is not None else None
                    w_sem = getattr(w, "_semester_id", None) if w is not None else None
                    if self._session is None and w_sess is not None:
                        self._session = w_sess
                    if not self._semester_id and w_sem:
                        self._semester_id = str(w_sem)
                    use_sess = self._session or w_sess
                    use_sem = self._semester_id or (str(w_sem) if w_sem else "")
                    self._schedule_cache[today_iso] = {
                        "date_iso": today_iso,
                        "classes": list(all_classes),
                        "semester_id": use_sem,
                        "session": use_sess,
                        "fetched_at": time.monotonic(),
                    }
                    if use_sess is not None and use_sem:
                        prefetched_auto = {
                            "status": "status_only",
                            "date_iso": today_iso,
                            "semester_id": use_sem,
                            "classes": list(all_classes),
                            "session": use_sess,
                        }
                self.start_checkin(target_setting_id=sid, auto_triggered=True, prefetched=prefetched_auto)
                return "auto_checkin"

        with self._cond:
            scr = self._view.get("screen")
            if (
                self._stop_event.is_set()
                or self._checkin_in_flight
                or scr == "login"
                or (scr == "error" and (self._view.get("askPin") or self._view.get("isAuthError")))
            ):
                return "noop"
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

    def _handle_upcoming_class(self, cls: Dict[str, Any], mins_until: int) -> bool:
        """Send a pre-class reminder notification when reminders are enabled."""
        if self._stop_event.is_set() or not bool(self._prefs.get("class_reminders", True)):
            return False
        today_iso = get_kl_now()[0]
        code = str(cls.get("courseCode") or "").strip()
        name = str(cls.get("courseName") or "").strip()
        start_t = str(cls.get("startClassTime") or cls.get("startTime") or "").strip()[:5]
        room = str(cls.get("roomName") or "Campus").strip() or "Campus"
        rkey = f"{today_iso}:{code or name}:{start_t}"
        risk_note = ""
        with self._cond:
            if rkey in self._reminded_class_keys:
                return False
            self._reminded_class_keys.add(rkey)
            stats_snap = self._stats_cache if isinstance(self._stats_cache, dict) else None
            if stats_snap is not None:
                for sc in stats_snap.get("courses") or []:
                    if not isinstance(sc, dict):
                        continue
                    cid_m = str(cls.get("courseId") or "").strip()
                    if (cid_m and str(sc.get("courseId") or "").strip() == cid_m) or (
                        code and str(sc.get("courseCode") or "").strip() == code
                    ):
                        if sc.get("skipTone") in ("danger", "warn") and sc.get("skipLabel"):
                            risk_note = f" · {sc['skipLabel']}"
                        break
        label = " ".join(p for p in (code, name) if p) or "Class"
        mins_lbl = max(1, int(mins_until))
        time_part = f" at {start_t}" if start_t else ""
        try:
            self._notify_fn(
                f"Class in {mins_lbl} min",
                f"{label} ({room}) starts{time_part}{risk_note}.",
            )
            return True
        except Exception:
            return False

    def _start_watcher(self, *, seed_open: bool = False) -> None:
        self._stop_watcher()
        if not self._enable_bg or self._stop_event.is_set():
            return
        u, p = self._get_active_creds()
        if not u or not p:
            return

        def on_open(newly_opened: List[Dict[str, Any]], all_classes: List[Dict[str, Any]]) -> None:
            self._handle_watcher_open(newly_opened, all_classes)

        def on_upcoming(cls: Dict[str, Any], mins_until: int) -> None:
            self._handle_upcoming_class(cls, mins_until)

        def on_status(outcome: Dict[str, Any]) -> None:
            classes = list((outcome or {}).get("classes") or [])
            date_iso = str((outcome or {}).get("date_iso") or get_kl_now()[0])
            if classes:
                with self._cond:
                    self._schedule_cache[date_iso] = {
                        "date_iso": date_iso,
                        "classes": classes,
                        "semester_id": self._semester_id,
                        "session": self._session,
                        "fetched_at": time.monotonic(),
                    }
                    if isinstance(self._last_today, dict) and (self._last_today.get("view") or {}).get("dateIso") == date_iso:
                        self._last_today["raw_classes"] = classes
            self._emit_tray_details()

        try:
            # Controller handles notifications inside _handle_watcher_open / _handle_upcoming_class.
            with self._cond:
                seed_sess = self._session
                seed_sem = self._semester_id
            if self._watcher_cls is AttendanceWatcher:
                w = self._watcher_cls(
                    u,
                    p,
                    on_open_classes=on_open,
                    on_upcoming_class=on_upcoming,
                    on_status_update=on_status,
                    notify_fn=lambda _t, _m: True,
                    initial_session=seed_sess,
                    initial_semester_id=seed_sem,
                )
            else:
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

    def _collect_schedule_map_locked(self) -> Dict[str, List[Dict[str, Any]]]:
        today_iso = get_kl_now()[0]
        by_date: Dict[str, List[Dict[str, Any]]] = {}
        for d, entry in self._schedule_cache.items():
            if isinstance(entry, dict):
                by_date[d] = list(entry.get("classes") or [])
        last_view = self._last_today.get("view") or {}
        if last_view.get("dateIso") == today_iso and self._last_today.get("raw_classes") is not None:
            by_date[today_iso] = list(self._last_today.get("raw_classes") or [])
        return by_date

    def _attach_course_sessions_locked(self, courses: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ensure every course summary carries chronological sessions (falling back to cached semester days)."""
        if not courses:
            return []
        need_any = any(not isinstance(c.get("sessions"), list) or not c.get("sessions") for c in courses if isinstance(c, dict))
        all_rows: List[Dict[str, Any]] = []
        if need_any:
            for d, rows in self._collect_schedule_map_locked().items():
                for r in rows:
                    if isinstance(r, dict):
                        if r.get("arrangeDate"):
                            all_rows.append(r)
                        else:
                            all_rows.append(dict(r, arrangeDate=d))
        out: List[Dict[str, Any]] = []
        for c in courses:
            if not isinstance(c, dict):
                continue
            item = dict(c)
            if (not isinstance(item.get("sessions"), list) or not item.get("sessions")) and all_rows:
                item["sessions"] = build_course_sessions(
                    all_rows,
                    course_id=str(item.get("courseId") or ""),
                    course_code=str(item.get("courseCode") or ""),
                )
            elif not isinstance(item.get("sessions"), list):
                item["sessions"] = []
            out.append(item)
        return out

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
                "prewarmed": True,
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
                            "prewarmed": True,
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
            need_stats = (
                bool(force_stats)
                or self._stats_cache is None
                or bool(self._stats_cache.get("_offline"))
            )
            if (not need_cal and not need_stats) or self._prewarm_running:
                return
            self._prewarm_running = True
            self._prewarm_seq += 1
            my_seq = self._prewarm_seq
            owner_user = self._active_user_cache

        def bg() -> None:
            cal: Optional[Dict[str, Any]] = None
            stats_res: Optional[Dict[str, Any]] = None
            refreshed_sem: Optional[str] = None
            try:
                u, p = self._get_active_creds()
                if owner_user and str(u or "").strip().upper() != owner_user:
                    return

                # Periodically revalidate cached semester_id (>24h old) off the critical path
                sem_age = time.time() - float(self._semester_saved_at or 0.0)
                if session is not None and (not semester_id or sem_age > 86400.0):
                    try:
                        live_sem = fetch_current_semester(session)
                        if live_sem and live_sem != semester_id:
                            refreshed_sem = live_sem
                    except Exception:
                        pass
                eff_sem = refreshed_sem or semester_id

                def _do_cal() -> Optional[Dict[str, Any]]:
                    if not need_cal:
                        return None
                    try:
                        return self._fetch_calendar_fn(session, semester_id=eff_sem)
                    except Exception:
                        return None

                def _do_stats() -> Optional[Dict[str, Any]]:
                    if not need_stats or not u or not p:
                        return None
                    try:
                        return self._fetch_stats_fn(u, p, session=session, semester_id=eff_sem)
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
                    if my_seq == self._prewarm_seq:
                        self._prewarm_running = False
                    if self._stop_event.is_set() or my_seq != self._prewarm_seq or (owner_user and self._active_user_cache != owner_user):
                        return
                    if refreshed_sem:
                        self._semester_id = refreshed_sem
                        self._semester_saved_at = time.time()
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
                        elif scr == "stats":
                            wk_lbl = self._current_week_label()
                            if wk_lbl:
                                self._view["weekLabel"] = wk_lbl
                                changed = True
                    if isinstance(stats_res, dict):
                        self._index_semester_classes_locked(
                            stats_res.get("semesterClasses"),
                            calendar=(cal if valid_cal else self._calendar_cache),
                        )
                        payload = {
                            "semesterId": str(stats_res.get("semesterId") or self._semester_id or ""),
                            "thresholdPercent": int(stats_res.get("thresholdPercent") or 80),
                            "overallRatePercent": stats_res.get("overallRatePercent"),
                            "atRiskCount": int(stats_res.get("atRiskCount") or 0),
                            "courses": self._attach_course_sessions_locked(list(stats_res.get("courses") or [])),
                        }
                        self._stats_cache = dict(payload)
                        if self._view.get("screen") == "stats":
                            self._view = {
                                "screen": "stats",
                                "activeDay": "stats",
                                "dayOffset": self._active_offset,
                                "weekLabel": self._current_week_label(),
                                "loading": False,
                                "offline": False,
                                **payload,
                            }
                            changed = True
                        elif self._view.get("screen") == "week":
                            week_data = build_week_schedule(
                                self._collect_schedule_map_locked(),
                                week_offset=self._active_week_offset,
                                calendar=(cal if valid_cal else self._calendar_cache),
                            )
                            self._view = {
                                "screen": "week",
                                "activeDay": "week",
                                "dayOffset": self._active_offset,
                                "loading": False,
                                "offline": False,
                                **week_data,
                            }
                            changed = True
                    persist_user = self._active_user_cache if (valid_cal or isinstance(stats_res, dict)) else ""
                    if changed:
                        self._emit_locked()
                if persist_user:
                    self._persist_offline_cache(persist_user)
                if isinstance(stats_res, dict):
                    self._emit_tray_details()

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
                stats_snap = dict(snap["stats"])
                stats_snap["_offline"] = True
                self._stats_cache = stats_snap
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
                snapshot["stats"] = {k: v for k, v in self._stats_cache.items() if k != "_offline"}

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

    def _enter_initial_screen(self, u: str, p: str) -> None:
        if len(self._saved_accounts_cache) > 1 and not getattr(self.args, "status", False):
            if self._enable_bg:
                # Pre-warm acad.xmu.edu.my TLS while user picks an account (~1-2s free headroom)
                tr_pre = HttpTransport()
                with self._cond:
                    self._prewarmed_transport = tr_pre
                tr_pre.prewarm_async(ACAD_BASE_URL)
            self.show_login(previous_user=u, allow_back=False, chooser_mode=True)
        elif u and p:
            self._hydrate_offline_cache(u)
            self._hydrate_portal_session(u)
            self.start_checkin()
        else:
            self.show_login()

    def _proceed_after_startup_update(self) -> None:
        with self._cond:
            if self._stop_event.is_set() or not self._startup_update_gate:
                return
            self._startup_update_gate = False
            u, p = self._creds_cache
        if not u or not p:
            u, p = self._get_active_creds()
        self._enter_initial_screen(u, p)

    def start(self) -> None:
        if getattr(self.args, "reset", False):
            self._clear_creds()
            try:
                self._clear_schedule_cache(None)
            except Exception:
                pass
            try:
                self._clear_session_cache(None)
            except Exception:
                pass
            u, p = self._refresh_account_cache()
        elif self._load_creds is load_credentials:
            with self._cond:
                u, p = self._creds_cache
            if not u or not p:
                u, p = self._refresh_account_cache()
        else:
            u, p = self._refresh_account_cache()

        can_auto_startup = False
        if self._enable_bg and not getattr(self.args, "reset", False) and bool(self._prefs.get("auto_update", True)):
            try:
                can_auto_startup = bool(self._can_auto_update_fn())
            except Exception:
                can_auto_startup = False

        if self._enable_bg:
            if self._sync_on:
                threading.Thread(target=lambda: self._heartbeat_fn(sync_enabled=True), daemon=True).start()
            if self.hud_enabled:
                threading.Thread(target=self._hud_loop, daemon=True).start()
            else:
                threading.Thread(target=self._wifi_chip_loop, daemon=True).start()
            if sys.platform == "darwin" and getattr(sys, "frozen", False):
                req_loc = self._on_request_location or request_macos_location_access
                threading.Timer(0.6, req_loc).start()

        if can_auto_startup:
            # Hydrate local caches now so jumping to Stats/Schedule during update check is instant.
            if u and p and len(self._saved_accounts_cache) <= 1:
                self._hydrate_offline_cache(u)
                self._hydrate_portal_session(u)
            with self._cond:
                self._startup_update_gate = True
                self._view = {
                    "screen": "loading",
                    "activeDay": "today",
                    "dayOffset": 0,
                    "headline": "Checking for updates…",
                    "detail": "",
                }
                self._emit_locked()
            threading.Thread(target=self._update_poll_loop, kwargs={"startup_gate": True}, daemon=True).start()
            return

        if self._enable_bg:
            threading.Thread(target=self._update_poll_loop, kwargs={"startup_gate": False}, daemon=True).start()
        self._enter_initial_screen(u, p)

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
        with self._cond:
            pre_tr = self._prewarmed_transport
            self._prewarmed_transport = None
            sess_to_close = self._session
            self._session = None
        if pre_tr is not None:
            try:
                pre_tr.close()
            except Exception:
                pass
        close_session(sess_to_close)
        with self._wifi_cond:
            self._wifi_cond.notify_all()
        with self._cond:
            self._cond.notify_all()

    def _notify_wifi_changed(self, *, os_event: bool = False) -> None:
        with self._wifi_cond:
            self._wifi_refresh_seq += 1
            if os_event:
                self._wifi_event_seq += 1
            self._wifi_cond.notify_all()

    def set_window_visible(self, visible: bool) -> None:
        flag = bool(visible)
        with self._wifi_cond:
            was_visible = self._window_visible
            self._window_visible = flag
            if flag and not was_visible:
                self._wifi_refresh_seq += 1
            self._wifi_cond.notify_all()

    def _wait_wifi_cycle(
        self,
        delay: Optional[float],
        *,
        since_seq: Optional[int] = None,
        since_event_seq: Optional[int] = None,
    ) -> bool:
        """Wait for `delay`s (or indefinitely when delay is None / window hidden) with zero busy polling.

        OS-level Wi-Fi / CaptiveNetwork events (`since_event_seq`) always wake the loop even while
        hidden or minimized so Srun captive-portal auto-login fires in the background at 0% idle CPU.
        """
        with self._wifi_cond:
            seq = self._wifi_refresh_seq if since_seq is None else since_seq
            if delay is None:
                while not self._stop_event.is_set():
                    if since_event_seq is not None and self._wifi_event_seq != since_event_seq:
                        return False
                    if self._window_visible and self._wifi_refresh_seq != seq:
                        return False
                    self._wifi_cond.wait()
                return True
            while not self._stop_event.is_set() and not self._window_visible:
                if since_event_seq is not None and self._wifi_event_seq != since_event_seq:
                    return False
                self._wifi_cond.wait()
            if self._stop_event.is_set():
                return True
            if self._wifi_refresh_seq != seq or (since_event_seq is not None and self._wifi_event_seq != since_event_seq):
                return False
            self._wifi_cond.wait(timeout=max(0.1, float(delay)))
            while not self._stop_event.is_set() and not self._window_visible:
                if since_event_seq is not None and self._wifi_event_seq != since_event_seq:
                    return False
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

    def _update_poll_loop(self, *, startup_gate: bool = False) -> None:
        retried_initial = False
        first_pass = True
        while not self._stop_event.is_set():
            use_startup = bool(startup_gate and first_pass)
            first_pass = False
            ok = self._poll_updates_bg(startup_gate=use_startup)
            if use_startup:
                with self._cond:
                    updating_now = bool(
                        self._update_view
                        and self._update_view.get("state") in ("updating", "restarting")
                    )
                    still_gated = self._startup_update_gate
                if still_gated and not updating_now:
                    self._proceed_after_startup_update()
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

    def _start_update_worker(self, *, auto_mode: bool, startup_gate: bool = False) -> Dict[str, Any]:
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
                if not auto_mode or (startup_gate and self._startup_update_gate and not self._auto_restart_canceled):
                    self._startup_update_gate = False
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
            if startup_gate and self._startup_update_gate and self._view.get("screen") == "loading":
                self._view["headline"] = f"Updating to v{ver}…" if ver else "Updating…"
                self._view["detail"] = "Login stays saved · restarting when ready"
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
                            commit_now = (not auto_mode) or (
                                startup_gate and self._startup_update_gate and not self._auto_restart_canceled
                            )
                            if commit_now:
                                was_startup = bool(startup_gate and self._startup_update_gate)
                                self._startup_update_gate = False
                                if was_startup and self._view.get("screen") == "loading":
                                    self._view["headline"] = f"Updated to v{ver}" if ver else "Update ready"
                                    self._view["detail"] = "Restarting Attendance…"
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
                        if startup_gate:
                            self._proceed_after_startup_update()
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
                    if startup_gate:
                        self._proceed_after_startup_update()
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

    def _poll_updates_bg(self, *, startup_gate: bool = False) -> bool:
        try:
            if self._update_check_fn is check_for_update:
                info = self._update_check_fn(
                    current_version=__version__,
                    timeout=(self._startup_update_timeout if startup_gate else 4.0),
                    attempts=(1 if startup_gate else None),
                    raise_on_error=True,
                )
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
            self._start_update_worker(auto_mode=True, startup_gate=startup_gate)
        return True

    def _try_auto_srun_login(
        self,
        wifi_info: Optional[Dict[str, Any]] = None,
        *,
        from_os_event: bool = False,
        force_check: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Silently authenticate XMUM's Srun3000 captive portal when connected to open 'Student' Wi-Fi."""
        srun_fn = self._srun_login_fn
        if srun_fn is None or self._stop_event.is_set():
            return None
        if getattr(self.args, "no_wifi_switch", False):
            return None
        u, p = self._get_active_creds()
        if not u or not p:
            return None
        wifi_p = self._get_active_wifi_password(u, p)
        with self._cond:
            if self._stop_event.is_set() or self._checkin_in_flight:
                return None
            if self._srun_auth_failed_creds == (u, wifi_p):
                return None

        try:
            is_open, open_ssid, client_ip = self._detect_open_wifi_fn(wifi_info)
        except Exception:
            return None
        if not is_open:
            return None

        if not self._srun_lock.acquire(blocking=False):
            return None
        try:
            now_m = time.monotonic()
            with self._cond:
                if self._stop_event.is_set() or self._checkin_in_flight:
                    return None
                if self._srun_auth_failed_creds == (u, wifi_p):
                    return None
                if not force_check:
                    min_gap = min(1.5, self._srun_cooldown_sec) if from_os_event else max(2.0, self._srun_cooldown_sec)
                    if self._srun_last_attempt_at > 0.0 and (now_m - self._srun_last_attempt_at) < min_gap:
                        return None
                    ok_ttl = self._srun_cooldown_sec if from_os_event else max(30.0, self._srun_cooldown_sec)
                    same_ok_target = (
                        self._srun_last_ok_key[0] == u
                        and (not client_ip or self._srun_last_ok_key[1] == client_ip)
                    )
                    if (
                        same_ok_target
                        and self._srun_last_ok_at > 0.0
                        and (now_m - self._srun_last_ok_at) < ok_ttl
                    ):
                        return None
                self._srun_last_attempt_at = now_m

            def _call_srun() -> Any:
                try:
                    return srun_fn(u, wifi_p, ip=client_ip, force_reauth=False, platform=sys.platform)
                except TypeError:
                    return srun_fn(u, wifi_p, ip=client_ip, force_reauth=False)

            res = _call_srun()
            if (
                isinstance(res, dict)
                and res.get("portal_unreachable")
                and from_os_event
                and not self._stop_event.wait(1.0)
            ):
                res = _call_srun()

            if not isinstance(res, dict):
                return None

            if res.get("auth_failed"):
                with self._cond:
                    self._srun_auth_failed_creds = (u, wifi_p)
                    self._wifi_auth_needed = True
                    self._wifi_auth_error = str(res.get("error") or "Wi-Fi portal rejected password")
                    self._emit_locked()
                return res

            if res.get("ok"):
                resolved_ip = str(res.get("ip") or client_ip or "")
                with self._cond:
                    self._srun_last_ok_key = (u, resolved_ip)
                    self._srun_last_ok_at = time.monotonic()
                    if self._wifi_auth_needed or self._wifi_auth_error:
                        self._wifi_auth_needed = False
                        self._wifi_auth_error = ""
                        self._emit_locked()
                if res.get("srun_authenticated"):
                    if not self._custom_srun_fn:
                        try:
                            save_last_wifi_user(u)
                        except Exception:
                            pass
                    if open_ssid:
                        self._apply_wifi_chip({"ssid": open_ssid, "bssid": str((wifi_info or {}).get("bssid") or "")})
                    try:
                        self._notify_fn("XMUM Wi-Fi", f"Signed in to {open_ssid or 'Student'} Wi-Fi as {u}.")
                    except Exception:
                        pass
            return res
        except Exception:
            return None
        finally:
            self._srun_lock.release()

    def _schedule_auto_srun_login(
        self,
        wifi_info: Optional[Dict[str, Any]] = None,
        *,
        from_os_event: bool = False,
        force_check: bool = False,
    ) -> None:
        if self._srun_login_fn is None or self._stop_event.is_set():
            return
        if self._enable_bg:
            snap = dict(wifi_info) if isinstance(wifi_info, dict) else None
            threading.Thread(
                target=self._try_auto_srun_login,
                args=(snap,),
                kwargs={"from_os_event": from_os_event, "force_check": force_check},
                daemon=True,
            ).start()
        else:
            self._try_auto_srun_login(wifi_info, from_os_event=from_os_event, force_check=force_check)

    def _wifi_chip_loop(self) -> None:
        event_driven = False
        obs: Optional[Any] = None
        if self._wifi_observer_cls is not None:
            try:
                obs = self._wifi_observer_cls(lambda: self._notify_wifi_changed(os_event=True))
                if obs.start():
                    self._wifi_observer = obs
                    event_driven = True
                else:
                    obs = None
            except Exception:
                obs = None
        last_event_seq = 0
        try:
            while not self._stop_event.is_set():
                with self._wifi_cond:
                    while (
                        not self._stop_event.is_set()
                        and not self._window_visible
                        and self._wifi_event_seq == last_event_seq
                    ):
                        self._wifi_cond.wait()
                    cycle_seq = self._wifi_refresh_seq
                    cur_event_seq = self._wifi_event_seq
                if self._stop_event.is_set():
                    break
                from_os_event = cur_event_seq != last_event_seq
                last_event_seq = cur_event_seq
                try:
                    info = self._wifi_info_fn()
                except Exception:
                    info = {}
                self._apply_wifi_chip(info)
                self._schedule_auto_srun_login(info, from_os_event=from_os_event)
                if event_driven:
                    if self._wait_wifi_cycle(None, since_seq=cycle_seq, since_event_seq=last_event_seq):
                        break
                    # Coalesce rapid multi-key SCDynamicStore bursts during AP roaming / DHCP / CaptiveNetwork
                    if self._stop_event.wait(0.25):
                        break
                else:
                    delay = _compute_wifi_poll_interval(info)
                    if self._wait_wifi_cycle(delay, since_seq=cycle_seq, since_event_seq=last_event_seq):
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
        if not ssid and str((info or {}).get("security") or "").strip().upper() == "NONE":
            try:
                is_open, inferred_ssid, _ = self._detect_open_wifi_fn(info)
                if is_open and inferred_ssid:
                    ssid = inferred_ssid
            except Exception:
                pass
        on_campus = is_campus_ssid(ssid)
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
            classes = list(self._last_today.get("raw_classes") or []) if last_view.get("dateIso") == today_iso else []
            if not classes:
                cached = self._schedule_cache.get(today_iso)
                if isinstance(cached, dict):
                    classes = list(cached.get("classes") or [])
        return select_hud_target_room(classes)

    def _reset_account_session_locked(self) -> None:
        self._previous_view = None
        self._previous_offset = 0
        self._active_week_offset = 0
        self._previous_user = ""
        self._auto_checked_ids.clear()
        self._reminded_class_keys.clear()
        close_session(self._session)
        self._session = None
        self._semester_id = None
        self._semester_saved_at = 0.0
        self._cached_open_class = None
        self._last_saved_session_sig = ("", "", "", "")
        self._schedule_cache.clear()
        self._stats_cache = None
        self._calendar_cache = None
        self._prewarm_running = False
        self._prewarm_seq += 1
        self._hydrated_user = ""
        self._last_today.clear()
        self._srun_auth_failed_creds = None
        self._srun_last_attempt_at = 0.0
        self._srun_last_ok_key = ("", "")
        self._srun_last_ok_at = 0.0
        self._wifi_auth_needed = False
        self._wifi_auth_error = ""

    def _build_today_view(
        self,
        classes: List[Dict[str, Any]],
        *,
        date_iso: str,
        date_label: str,
        username: str,
        offline: bool = False,
        cal_meta: Optional[Dict[str, Any]] = None,
        kind: Optional[str] = None,
        headline: Optional[str] = None,
        course: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        meta = cal_meta if cal_meta is not None else self._date_cal_meta(date_iso, classes)
        ser_rows = []
        for c in classes:
            row = _serialize_class(c, "today", day_offset=0)
            if offline:
                row["canCheckin"] = False
                if row.get("badge") == "Open":
                    row["badge"] = "Offline"
                    row["badgeTone"] = "warn"
            ser_rows.append(row)
        resolved_kind = kind if kind is not None else ("offline_cached" if offline else "none_open")
        resolved_headline = headline if headline is not None else ("Offline · cached" if offline else _today_idle_status(classes))
        return {
            "screen": "today",
            "activeDay": "today",
            "dayOffset": 0,
            "kind": resolved_kind,
            "offline": offline,
            "headline": resolved_headline,
            "course": course,
            "classes": ser_rows,
            "dateIso": date_iso,
            "dateLabel": date_label,
            "weekLabel": meta["weekLabel"],
            "holiday": meta["holiday"],
            "username": username,
        }

    def _hud_loop(self) -> None:
        obs: Optional[Any] = None
        if self._wifi_observer_cls is not None:
            try:
                obs = self._wifi_observer_cls(lambda: self._notify_wifi_changed(os_event=True))
                if obs.start():
                    self._wifi_observer = obs
                else:
                    obs = None
            except Exception:
                obs = None
        last_event_seq = 0
        try:
            while not self._stop_event.is_set():
                with self._wifi_cond:
                    while (
                        not self._stop_event.is_set()
                        and not self._window_visible
                        and self._wifi_event_seq == last_event_seq
                    ):
                        self._wifi_cond.wait()
                    cycle_seq = self._wifi_refresh_seq
                    cur_event_seq = self._wifi_event_seq
                    visible_now = self._window_visible
                if self._stop_event.is_set():
                    break
                from_os_event = cur_event_seq != last_event_seq
                last_event_seq = cur_event_seq
                if not visible_now:
                    try:
                        info = self._wifi_info_fn()
                    except Exception:
                        info = {}
                    self._apply_wifi_chip(info)
                    self._schedule_auto_srun_login(info, from_os_event=from_os_event)
                    if self._stop_event.wait(0.25):
                        break
                    continue
                room = self._hud_target_room()
                try:
                    snap = self._hud_telemetry_fn(room, sync_enabled=self._sync_on)
                except Exception:
                    snap = None
                if isinstance(snap, dict) and not self._stop_event.is_set():
                    self._apply_wifi_chip(snap)
                    self._schedule_auto_srun_login(snap, from_os_event=from_os_event)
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
                if self._wait_wifi_cycle(3.0, since_seq=cycle_seq, since_event_seq=last_event_seq):
                    break
        finally:
            if obs is not None:
                try:
                    obs.stop()
                except Exception:
                    pass
                if self._wifi_observer is obs:
                    self._wifi_observer = None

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
        wifi_accts_map = {a: self._has_custom_wifi_pw_for(a) for a in saved}
        with self._cond:
            self._startup_update_gate = False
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
                can_go_back = False
                self._reset_account_session_locked()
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
                "wifiAccounts": wifi_accts_map,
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
                w = self._watcher
                w_sess = getattr(w, "_session", None) if w is not None else None
                w_sem = getattr(w, "_semester_id", None) if w is not None else None
                if self._session is None and w_sess is not None:
                    self._session = w_sess
                if not self._semester_id and w_sem:
                    self._semester_id = str(w_sem)
                self._schedule_cache[today_iso] = {
                    "date_iso": today_iso,
                    "classes": list(all_classes),
                    "semester_id": self._semester_id,
                    "session": self._session,
                    "fetched_at": time.monotonic(),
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
                cur_sid = (self._view.get("course") or {}).get("settingId")
                if self._view.get("screen") == "open_alert" and cur_sid == summary.get("settingId"):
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
        req_id: Optional[int] = None,
    ) -> None:
        clean_user = str(auth_user or "").strip().upper()
        clean_code = str(cas_code or "").strip().upper()
        can_inline_pw = bool(clean_user) and clean_code not in ("NOUSER", "USERLOCK", "USERDISABLED")
        with self._cond:
            if self._stop_event.is_set() or (req_id is not None and req_id != self._active_req_id):
                return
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

    def _verify_signed_in_bg(
        self,
        username: str,
        date_iso: str,
        session: Optional[Dict[str, Any]],
        semester_id: Optional[str],
        submitted_results: List[Dict[str, Any]],
        req_id: int,
    ) -> None:
        """Silently reconcile optimistic fast-verify sign-in against the Academic Portal."""
        if not self._enable_bg or session is None or not semester_id or self._stop_event.is_set():
            return
        if not isinstance(session.get("transport"), HttpTransport):
            return

        def bg() -> None:
            try:
                refreshed = fetch_daily_classes(session, date_iso=date_iso, semester_id=semester_id)
            except Exception:
                return
            if not refreshed or self._stop_event.is_set():
                return
            submitted_sids = {
                str(r.get("settingId") or "").strip()
                for r in submitted_results
                if r.get("submitted") and r.get("settingId")
            }
            still_unsigned = any(
                str(c.get("settingId") or "").strip() in submitted_sids and not is_signed_in(c)
                for c in refreshed
            )
            date_label = _format_compact_date(date_iso, date_iso)
            cal_meta = self._date_cal_meta(date_iso, refreshed)
            with self._cond:
                if req_id != self._active_req_id or self._stop_event.is_set():
                    return
                self._schedule_cache[date_iso] = {
                    "date_iso": date_iso,
                    "classes": refreshed,
                    "semester_id": self._semester_id,
                    "session": self._session,
                    "fetched_at": time.monotonic(),
                }
                if still_unsigned:
                    # Server unexpectedly still shows unsigned: reconcile honestly so user can retry.
                    reconciled = self._build_today_view(
                        refreshed,
                        date_iso=date_iso,
                        date_label=date_label,
                        username=username,
                        cal_meta=cal_meta,
                        kind="none_open",
                        headline=_today_idle_status(refreshed),
                        course=None,
                    )
                    self._last_today = {"raw_classes": refreshed, "view": reconciled}
                    if self._view.get("screen") == "today" and self._view.get("dateIso") == date_iso:
                        self._view = dict(reconciled)
                        self._emit_locked()
                else:
                    if isinstance(self._last_today, dict):
                        self._last_today["raw_classes"] = refreshed
                        lv = self._last_today.get("view")
                        if isinstance(lv, dict) and lv.get("dateIso") == date_iso:
                            lv["classes"] = [_serialize_class(c, "today", day_offset=0) for c in refreshed]
                    if self._view.get("screen") == "today" and self._view.get("dateIso") == date_iso:
                        self._view["classes"] = [_serialize_class(c, "today", day_offset=0) for c in refreshed]
                        self._emit_locked()
            self._persist_offline_cache(username)

        threading.Thread(target=bg, daemon=True).start()

    def start_checkin(
        self,
        *,
        pin_code: str = "",
        target_setting_id: str = "",
        auto_triggered: bool = False,
        prefetched: Optional[Dict[str, Any]] = None,
    ) -> None:
        from .app import _auth_error_headline, _is_pin_error

        username, password = self._get_active_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)
        self._hydrate_portal_session(username)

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
                "Checking in…"
                if (target_setting_id or pin_code)
                else "Checking attendance…"
            )
        )

        today_iso_now = get_kl_now()[0]
        ssid_hint = self._campus_ssid_hint()
        with self._cond:
            self._startup_update_gate = False
            self._active_req_id += 1
            self._active_offset = 0
            self._checkin_in_flight = True
            self._pause_auto_restart_countdown_locked()
            req_id = self._active_req_id
            cur_session = self._session
            cur_sem = self._semester_id
            use_prefetched = prefetched
            if use_prefetched is None and not status_only and (target_setting_id or pin_code):
                use_prefetched = self._build_prefetched_from_cache_locked(
                    today_iso_now,
                    target_setting_id=target_setting_id,
                )
            if (
                use_prefetched is None
                and not status_only
                and not target_setting_id
                and cur_session is not None
                and cur_sem
                and isinstance(self._cached_open_class, dict)
            ):
                disk_open = self._cached_open_class
                self._cached_open_class = None
                if is_open_for_student(disk_open, today_iso=today_iso_now):
                    use_prefetched = {
                        "status": "status_only",
                        "date_iso": today_iso_now,
                        "semester_id": cur_sem,
                        "classes": [dict(disk_open)],
                        "session": cur_session,
                        "speculative": True,
                    }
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
                runner_extra: Dict[str, Any] = {}
                if use_prefetched is not None and _supports_kwarg(self._checkin_runner, "prefetched"):
                    runner_extra["prefetched"] = use_prefetched
                if _supports_kwarg(self._checkin_runner, "fast_verify"):
                    runner_extra["fast_verify"] = True
                if ssid_hint and _supports_kwarg(self._checkin_runner, "preferred_ssid"):
                    runner_extra["preferred_ssid"] = ssid_hint
                if _supports_kwarg(self._checkin_runner, "wifi_password"):
                    runner_extra["wifi_password"] = self._get_active_wifi_password(username, password)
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
                    **runner_extra,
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
                        "fetched_at": time.monotonic(),
                    }
                    sess_to_save, sem_to_save = self._session, self._semester_id

                st = outcome["status"]
                date_label = _format_compact_date(date_iso, date_iso)
                cal_meta = self._date_cal_meta(date_iso, classes)
                closed_fail = st == "failed" and (
                    bool(outcome.get("closed")) or is_closed_or_ended_error(str(outcome.get("message") or ""))
                )
                self._persist_portal_session(
                    username,
                    sess_to_save,
                    sem_to_save,
                    classes=classes,
                    clear_open=(st in ("signed_in", "already_signed_in", "none_open") or closed_fail),
                )
                self._persist_offline_cache(username)
                if st == "signed_in":
                    first = outcome["results"][0]
                    today_view = self._build_today_view(
                        classes,
                        date_iso=date_iso,
                        date_label=date_label,
                        username=username,
                        cal_meta=cal_meta,
                        kind="signed_in",
                        headline="Signed in",
                        course=_serialize_course_summary(first),
                    )
                    with self._cond:
                        if req_id != self._active_req_id or self._stop_event.is_set():
                            return
                        self._last_today = {"raw_classes": classes, "view": today_view}
                        self._view = dict(today_view)
                        self._emit_locked()
                        sess_snap, sem_snap = self._session, self._semester_id
                    if outcome.get("needs_verify"):
                        self._verify_signed_in_bg(
                            username,
                            date_iso,
                            sess_snap,
                            sem_snap,
                            list(outcome.get("results") or []),
                            req_id,
                        )
                    self._ensure_calendar_bg(sess_snap, sem_snap, force_stats=True)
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
                    today_view = self._build_today_view(
                        classes,
                        date_iso=date_iso,
                        date_label=date_label,
                        username=username,
                        cal_meta=cal_meta,
                        kind="already_signed_in",
                        headline="Already signed in",
                        course=_serialize_course_summary(course),
                    )
                    with self._cond:
                        if req_id != self._active_req_id or self._stop_event.is_set():
                            return
                        self._last_today = {"raw_classes": classes, "view": today_view}
                        self._view = dict(today_view)
                        self._emit_locked()
                        sess_snap, sem_snap = self._session, self._semester_id
                    self._ensure_calendar_bg(sess_snap, sem_snap, force_stats=True)
                    code_lbl = course.get("courseCode") or course.get("courseName") or "Class"
                    self._set_tray(f"Signed in: {code_lbl}", "checkmark.circle.fill")
                    self._launch_ap_report(course)
                    self._start_watcher()
                    self._cleanup_legacy_bg_once()
                elif st in ("none_open", "status_only"):
                    headline = _today_idle_status(classes) if st == "none_open" else ""
                    today_view = self._build_today_view(
                        classes,
                        date_iso=date_iso,
                        date_label=date_label,
                        username=username,
                        cal_meta=cal_meta,
                        kind=st,
                        headline=headline,
                        course=None,
                    )
                    with self._cond:
                        if req_id != self._active_req_id or self._stop_event.is_set():
                            return
                        self._last_today = {"raw_classes": classes, "view": today_view}
                        self._view = dict(today_view)
                        self._emit_locked()
                        sess_snap, sem_snap = self._session, self._semester_id
                    self._ensure_calendar_bg(sess_snap, sem_snap, force_stats=True)
                    open_cls = next(iter(select_open_classes(classes)), None)
                    if open_cls:
                        code_lbl = open_cls.get("courseCode") or open_cls.get("courseName") or "Class"
                        room_lbl = open_cls.get("roomName") or "Campus"
                        self._set_tray(f"OPEN: {code_lbl} ({room_lbl})", "exclamationmark.circle.fill")
                    else:
                        _, now_hhmm, _, _ = get_kl_now()
                        nxt = next((c for c in classes if (c.get("startClassTime") or "") >= now_hhmm and not is_signed_in(c)), None)
                        idle_lbl = _today_idle_status(classes)
                        tray_txt = (
                            f"Next: {nxt.get('courseCode') or 'Class'} at {nxt.get('startClassTime')}"
                            if nxt and idle_lbl in ("No open attendance", "Attendance not open yet")
                            else idle_lbl
                        )
                        self._set_tray(tray_txt, "checkmark.circle")
                    self._start_watcher()
                    self._cleanup_legacy_bg_once()
                else:
                    msg = outcome.get("message") or "Connect to Student or Student-5G Wi-Fi in class."
                    ask_pin = _is_pin_error(msg)
                    is_closed = bool(outcome.get("closed")) or is_closed_or_ended_error(msg)
                    self._show_error(
                        "PIN required" if ask_pin else ("Attendance closed" if is_closed else "Sign-in failed"),
                        msg,
                        ask_pin=ask_pin,
                        target_setting_id=target_setting_id,
                        req_id=req_id,
                    )
                    self._ensure_calendar_bg(sess_to_save, sem_to_save)
                    if auto_triggered:
                        with self._cond:
                            still_active = req_id == self._active_req_id and not self._stop_event.is_set()
                        if still_active:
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
                    if req_id != self._active_req_id or self._stop_event.is_set():
                        return
                    close_session(self._session)
                    self._session = None
                    self._creds_cache = ("", "")
                try:
                    self._clear_session_cache(username)
                except Exception:
                    pass
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                    req_id=req_id,
                )
                if auto_triggered and self._on_restore_window is not None:
                    with self._cond:
                        still_active = req_id == self._active_req_id and not self._stop_event.is_set()
                    if still_active:
                        try:
                            self._on_restore_window()
                        except Exception:
                            pass
            except Exception as exc:
                with self._cond:
                    if req_id != self._active_req_id or self._stop_event.is_set():
                        return
                    self._session = None
                    today_iso_fb = get_kl_now()[0]
                    cached_today = self._schedule_cache.get(today_iso_fb)
                if not auto_triggered and isinstance(cached_today, dict):
                    fb_classes = list(cached_today.get("classes") or [])
                    date_lbl = _format_compact_date(today_iso_fb, today_iso_fb)
                    offline_view = self._build_today_view(
                        fb_classes,
                        date_iso=today_iso_fb,
                        date_label=date_lbl,
                        username=username,
                        offline=True,
                    )
                    with self._cond:
                        if req_id != self._active_req_id or self._stop_event.is_set():
                            return
                        self._last_today = {"raw_classes": fb_classes, "view": offline_view}
                        self._view = dict(offline_view)
                        self._emit_locked()
                    self._set_tray("Offline · cached schedule", "wifi.slash")
                    self._start_watcher()
                    return
                err_msg = str(exc)
                if wifi and not wifi.get("skipped") and not wifi.get("on_campus"):
                    reason = wifi.get("error") or "Connect to Student / Student-5G Wi-Fi"
                    err_msg = f"{reason}.\n\n{err_msg}"
                self._show_error("Connection error", err_msg, req_id=req_id)
                if auto_triggered and self._on_restore_window is not None:
                    with self._cond:
                        still_active = req_id == self._active_req_id and not self._stop_event.is_set()
                    if still_active:
                        try:
                            self._on_restore_window()
                        except Exception:
                            pass
            finally:
                should_check_srun = False
                with self._cond:
                    if req_id == self._active_req_id:
                        self._checkin_in_flight = False
                        should_check_srun = (
                            not self._stop_event.is_set()
                            and not (self._view.get("screen") == "error" and self._view.get("isAuthError"))
                        )
                        self._cond.notify_all()
                        self._maybe_start_auto_restart_countdown_locked()
                if should_check_srun:
                    self._schedule_auto_srun_login(None, from_os_event=False)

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
                delta = max(-60, min(60, int(day_offset)))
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

        username, password = self._get_active_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)
        self._hydrate_portal_session(username)

        target_iso = offset_date_iso(today_iso, delta)
        date_label = _format_compact_date(target_iso, today_iso)

        with self._cond:
            self._startup_update_gate = False
            self._active_offset = delta
            cached = self._schedule_cache.get(target_iso)
            stale_today_cache = delta == 0 and isinstance(cached, dict) and bool(cached.get("prewarmed"))
            if not force_refresh and cached is not None and not stale_today_cache:
                self._active_req_id += 1
                self._checkin_in_flight = False
                classes = list(cached.get("classes") or [])
                cmeta = self._date_cal_meta(target_iso, classes)
                if delta == 0:
                    today_view = self._build_today_view(
                        classes,
                        date_iso=target_iso,
                        date_label=date_label,
                        username=username,
                        offline=bool(cached.get("offline")),
                        cal_meta=cmeta,
                    )
                    self._last_today = {"raw_classes": classes, "view": today_view}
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
                        "fetched_at": time.monotonic(),
                    }
                    cmeta = self._date_cal_meta(target_iso, classes)
                    if delta == 0:
                        prev_v = (self._last_today.get("view") or {}) if isinstance(self._last_today, dict) else {}
                        keep_banner = (
                            prev_v.get("dateIso") == target_iso
                            and prev_v.get("kind") in ("signed_in", "already_signed_in")
                        )
                        today_view = self._build_today_view(
                            classes,
                            date_iso=target_iso,
                            date_label=date_label,
                            username=username,
                            cal_meta=cmeta,
                            kind=prev_v.get("kind") if keep_banner else "none_open",
                            headline=prev_v.get("headline") if keep_banner else _today_idle_status(classes),
                            course=prev_v.get("course") if keep_banner else None,
                        )
                        self._last_today = {"raw_classes": classes, "view": today_view}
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
                self._persist_portal_session(username, self._session, self._semester_id)
                self._persist_offline_cache(username)
                self._ensure_calendar_bg(self._session, self._semester_id)
            except AuthError as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    close_session(self._session)
                    self._session = None
                    self._creds_cache = ("", "")
                try:
                    self._clear_session_cache(username)
                except Exception:
                    pass
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                    req_id=req_id,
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
                            offline_view = self._build_today_view(
                                classes,
                                date_iso=target_iso,
                                date_label=date_label,
                                username=username,
                                offline=True,
                                cal_meta=cmeta,
                            )
                            self._last_today = {"raw_classes": classes, "view": offline_view}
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
                self._show_error("Schedule error", str(exc), req_id=req_id)

        threading.Thread(target=worker, daemon=True).start()

    def load_attendance_stats(self, *, force_refresh: bool = False) -> None:
        from .app import _auth_error_headline

        username, password = self._get_active_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)
        self._hydrate_portal_session(username)

        with self._cond:
            self._startup_update_gate = False
            if not force_refresh and self._stats_cache is not None and not self._stats_cache.get("_offline"):
                self._active_req_id += 1
                self._checkin_in_flight = False
                cached = {k: v for k, v in self._stats_cache.items() if k != "_offline"}
                cached["courses"] = self._attach_course_sessions_locked(list(cached.get("courses") or []))
                self._view = {
                    "screen": "stats",
                    "activeDay": "stats",
                    "dayOffset": self._active_offset,
                    "weekLabel": self._current_week_label(),
                    "loading": False,
                    "offline": False,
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
                    self._index_semester_classes_locked(res.get("semesterClasses"))
                    payload = {
                        "semesterId": str(res.get("semesterId") or self._semester_id or ""),
                        "thresholdPercent": int(res.get("thresholdPercent") or 80),
                        "overallRatePercent": res.get("overallRatePercent"),
                        "atRiskCount": int(res.get("atRiskCount") or 0),
                        "courses": self._attach_course_sessions_locked(list(res.get("courses") or [])),
                    }
                    self._stats_cache = dict(payload)
                    self._view = {
                        "screen": "stats",
                        "activeDay": "stats",
                        "dayOffset": self._active_offset,
                        "weekLabel": self._current_week_label(),
                        "loading": False,
                        **payload,
                    }
                    self._emit_locked()
                self._emit_tray_details()
                self._persist_portal_session(username, self._session, self._semester_id)
                self._persist_offline_cache(username)
                self._ensure_calendar_bg(self._session, self._semester_id)
            except AuthError as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    close_session(self._session)
                    self._session = None
                    self._creds_cache = ("", "")
                try:
                    self._clear_session_cache(username)
                except Exception:
                    pass
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                    req_id=req_id,
                )
            except Exception as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    if self._stats_cache is not None:
                        cached = {k: v for k, v in self._stats_cache.items() if k != "_offline"}
                        cached["courses"] = self._attach_course_sessions_locked(list(cached.get("courses") or []))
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
                self._show_error("Stats error", str(exc), req_id=req_id)

        threading.Thread(target=worker, daemon=True).start()

    def load_week(self, *, week_offset: int = 0, force_refresh: bool = False) -> None:
        from .app import _auth_error_headline

        try:
            w_off = max(-8, min(8, int(week_offset)))
        except (TypeError, ValueError):
            w_off = 0

        username, password = self._get_active_creds()
        if not username or not password:
            self.show_login()
            return
        self._hydrate_offline_cache(username)
        self._hydrate_portal_session(username)

        with self._cond:
            self._startup_update_gate = False
            self._active_week_offset = w_off
            sched_map = self._collect_schedule_map_locked()
            has_multi_day = len(sched_map) > 1 or (self._stats_cache is not None and not self._stats_cache.get("_offline"))
            if not force_refresh and has_multi_day:
                self._active_req_id += 1
                self._checkin_in_flight = False
                week_data = build_week_schedule(
                    sched_map,
                    week_offset=w_off,
                    calendar=self._calendar_cache,
                )
                is_offline = bool(
                    self._stats_cache is not None and self._stats_cache.get("_offline")
                ) and all(
                    bool((self._schedule_cache.get(d["dateIso"]) or {}).get("offline", True))
                    for d in week_data["days"]
                    if d["dateIso"] in self._schedule_cache
                )
                self._view = {
                    "screen": "week",
                    "activeDay": "week",
                    "dayOffset": self._active_offset,
                    "loading": False,
                    "offline": is_offline,
                    **week_data,
                }
                self._emit_locked()
                return

            self._active_req_id += 1
            self._checkin_in_flight = False
            req_id = self._active_req_id
            cur_session = self._session
            cur_sem = self._semester_id
            preview_week = build_week_schedule(
                sched_map,
                week_offset=w_off,
                calendar=self._calendar_cache,
            )
            self._view = {
                "screen": "week",
                "activeDay": "week",
                "dayOffset": self._active_offset,
                "loading": True,
                "offline": False,
                **preview_week,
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
                    self._index_semester_classes_locked(res.get("semesterClasses"))
                    payload = {
                        "semesterId": str(res.get("semesterId") or self._semester_id or ""),
                        "thresholdPercent": int(res.get("thresholdPercent") or 80),
                        "overallRatePercent": res.get("overallRatePercent"),
                        "atRiskCount": int(res.get("atRiskCount") or 0),
                        "courses": self._attach_course_sessions_locked(list(res.get("courses") or [])),
                    }
                    self._stats_cache = dict(payload)
                    week_data = build_week_schedule(
                        self._collect_schedule_map_locked(),
                        week_offset=w_off,
                        calendar=self._calendar_cache,
                    )
                    self._view = {
                        "screen": "week",
                        "activeDay": "week",
                        "dayOffset": self._active_offset,
                        "loading": False,
                        "offline": False,
                        **week_data,
                    }
                    self._emit_locked()
                self._emit_tray_details()
                self._persist_portal_session(username, self._session, self._semester_id)
                self._persist_offline_cache(username)
                self._ensure_calendar_bg(self._session, self._semester_id)
            except AuthError as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    close_session(self._session)
                    self._session = None
                    self._creds_cache = ("", "")
                try:
                    self._clear_session_cache(username)
                except Exception:
                    pass
                self._show_error(
                    _auth_error_headline(exc),
                    str(exc),
                    is_auth_error=True,
                    auth_user=username,
                    cas_code=getattr(exc, "cas_code", ""),
                    req_id=req_id,
                )
            except Exception as exc:
                with self._cond:
                    if req_id != self._active_req_id:
                        return
                    sched_fb = self._collect_schedule_map_locked()
                    if sched_fb:
                        week_fb = build_week_schedule(
                            sched_fb,
                            week_offset=w_off,
                            calendar=self._calendar_cache,
                        )
                        self._view = {
                            "screen": "week",
                            "activeDay": "week",
                            "dayOffset": self._active_offset,
                            "loading": False,
                            "offline": True,
                            **week_fb,
                        }
                        self._emit_locked()
                        return
                self._show_error("Week schedule error", str(exc), req_id=req_id)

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

        if action == "load_week":
            self.load_week(
                week_offset=payload.get("weekOffset", 0),
                force_refresh=bool(payload.get("forceRefresh", False)),
            )
            return {"ok": True}

        if action == "step_week":
            try:
                step = int(payload.get("delta") or 0)
            except (TypeError, ValueError):
                step = 0
            step = -1 if step < 0 else (1 if step > 0 else 0)
            if step != 0:
                self.load_week(week_offset=self._active_week_offset + step)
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
                with self._cond:
                    cur_screen = self._view.get("screen")
                if cur_screen == "week":
                    self.load_week(week_offset=self._active_week_offset + step)
                else:
                    self.load_schedule_day(day_offset=self._active_offset + step)
            return {"ok": True}

        if action == "open_portal":
            try:
                self._open_url_fn(PORTAL_ATTENDANCE_URL)
            except Exception:
                return {"ok": False, "error": "Could not open browser"}
            return {"ok": True}

        if action in ("login_save", "update_password"):
            u = str(payload.get("username") or "").strip().upper()
            p = str(payload.get("password") or "")
            wifi_p = str(payload.get("wifiPassword") or "")
            clear_wifi_p = bool(payload.get("clearWifiPassword", False))
            if not u or not p:
                err_txt = "Enter Student ID and password." if action == "login_save" else "Enter password."
                if action == "login_save":
                    with self._cond:
                        if self._view.get("screen") == "login":
                            self._view["error"] = err_txt
                            self._emit_locked()
                return {"ok": False, "error": err_txt}
            try:
                self._save_creds(u, p)
                if wifi_p:
                    self._save_wifi_pw(u, wifi_p)
                elif clear_wifi_p:
                    self._save_wifi_pw(u, "")
            except Exception as exc:
                err_txt = f"Could not save credentials: {exc}"
                with self._cond:
                    if self._view.get("screen") == "login":
                        self._view["error"] = err_txt
                        self._emit_locked()
                return {"ok": False, "error": err_txt}
            self._invalidate_wifi_pw_cache(u)
            self._refresh_account_cache()
            with self._cond:
                self._reset_account_session_locked()
            try:
                self._clear_session_cache(u)
            except Exception:
                pass
            self._hydrate_offline_cache(u)
            self.start_checkin()
            return {"ok": True}

        if action == "save_wifi_password":
            u = str(payload.get("username") or self._active_user_cache or "").strip().upper()
            wp = str(payload.get("wifiPassword") or "")
            if not u:
                return {"ok": False, "error": "Sign in to an account first."}
            try:
                self._save_wifi_pw(u, wp)
            except Exception as exc:
                return {"ok": False, "error": f"Could not save Wi-Fi password: {exc}"}
            self._invalidate_wifi_pw_cache(u)
            with self._cond:
                self._srun_auth_failed_creds = None
                self._srun_last_attempt_at = 0.0
                self._srun_last_ok_key = ("", "")
                self._srun_last_ok_at = 0.0
                self._wifi_auth_needed = False
                self._wifi_auth_error = ""
                if self._view.get("screen") == "login":
                    wmap = dict(self._view.get("wifiAccounts") or {})
                    wmap[u] = bool(wp)
                    self._view["wifiAccounts"] = wmap
                self._emit_locked()
            self._schedule_auto_srun_login(None, from_os_event=True, force_check=True)
            return {"ok": True, "hasWifiPassword": bool(wp)}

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
                    self._reset_account_session_locked()
                self._hydrate_offline_cache(acct)
                self._hydrate_portal_session(acct)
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
                self._invalidate_wifi_pw_cache(acct)
                try:
                    self._clear_schedule_cache(acct)
                except Exception:
                    pass
                try:
                    self._clear_session_cache(acct)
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
            if key in ("refresh_wifi", "auto_checkin_ap", "auto_update", "class_reminders"):
                default_val = key in ("refresh_wifi", "auto_update", "class_reminders")
                with self._cond:
                    self._prefs[key] = bool(payload.get("value", default_val))
                    try:
                        self._save_prefs(self._prefs)
                    except Exception as exc:
                        return {"ok": False, "error": f"Could not save setting: {exc}"}
                    self._emit_locked()
                return {"ok": True}
            return {"ok": False, "error": "Unsupported preference"}

        if action == "apply_update":
            return self._start_update_worker(auto_mode=False)

        if action == "cancel_auto_restart":
            resume_startup = False
            with self._cond:
                resume_startup = self._startup_update_gate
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
            if resume_startup:
                self._proceed_after_startup_update()
            return {"ok": True}

        if action == "dismiss_update":
            resume_startup = False
            with self._cond:
                resume_startup = self._startup_update_gate
                if self._update_view is not None:
                    ver = str(self._update_view.get("version") or "").lstrip("vV")
                    if ver:
                        self._dismissed_update_ver = ver
                self._auto_restart_canceled = True
                self._auto_restart_seq += 1
                self._update_view = None
                self._emit_locked()
            if resume_startup:
                self._proceed_after_startup_update()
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
                try:
                    res = bridge.controller.handle_action(body)
                except Exception as exc:
                    self._send_json(500, {"ok": False, "error": str(exc) or "Internal error"})
                    return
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
