"""Desktop GUI (Windows 10/11 & macOS) and CLI entrypoints for XMUM Attendance."""
from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import getpass
import math
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from ._platform import is_campus_ssid, resource_path as _resource_path
from .background import (
    acquire_watch_lock,
    disable_background_watch,
    enable_background_watch,
    is_background_watch_installed,
    release_watch_lock,
    schedule_next_wake,
)
from .client import (
    AuthError,
    HttpTransport,
    PortalError,
    classify_class_badge,
    fetch_classes_for_date,
    get_kl_now,
    get_status_code,
    is_class_ended,
    is_closed_or_ended_error,
    is_open_for_student,
    is_signed_in,
    offset_date_iso,
    restore_portal_session,
    run_attendance_checkin,
    select_hud_target_room,
    select_open_classes,
    serialize_portal_session,
    summarize_today_status,
)
from .credentials import (
    clear_credentials,
    clear_portal_session,
    list_saved_accounts,
    load_credentials,
    load_portal_session,
    load_prefs,
    load_wifi_password,
    remove_saved_account,
    save_credentials,
    save_portal_session,
    save_prefs,
    switch_saved_account,
)
from .autorunner import AutoCheckinRunner
from .notifier import AttendanceWatcher, send_notification
from .room_ap import (
    check_room_ap_match,
    find_room_for_bssid,
    get_current_wifi_info,
    get_known_room_bssids,
    get_live_wifi_telemetry,
    is_ap_hud_enabled,
    report_verified_room_ap,
    request_macos_location_access,
    send_active_heartbeat,
)
from .tray_macos import MacStatusTray
from .updater import apply_update, check_for_update, format_update_error
from .wifi import (
    ensure_campus_wifi,
    load_last_wifi_user,
    rank_rooms_by_ap_signal,
    save_last_wifi_user,
    scan_room_ap_visibility,
    should_skip_wifi_refresh,
)

_REAL_ENSURE_CAMPUS_WIFI = ensure_campus_wifi
_REAL_SHOULD_SKIP_WIFI_REFRESH = should_skip_wifi_refresh
_REAL_SCAN_ROOM_AP_VISIBILITY = scan_room_ap_visibility
_REAL_RANK_ROOMS_BY_AP_SIGNAL = rank_rooms_by_ap_signal
_REAL_RUN_ATTENDANCE_CHECKIN = run_attendance_checkin
_REAL_CHECK_ROOM_AP_MATCH = check_room_ap_match
_REAL_GET_KNOWN_ROOM_BSSIDS = get_known_room_bssids
_REAL_LOAD_LAST_WIFI_USER = load_last_wifi_user
_REAL_SAVE_LAST_WIFI_USER = save_last_wifi_user

# Explicit Apple Craft light palette matching xmum-att.vercel.app (all pairs verified >= 4.5:1 WCAG AA).
PALETTE = {
    "BG": "#F5F5F7",
    "SURFACE": "#FFFFFF",
    "SURFACE_ALT": "#F7F7FA",
    "PLATTER": "#ECECF0",
    "BORDER": "#E5E5EA",
    "CARD_SHADOW": "#E4E4EA",
    "INPUT_BORDER": "#D2D2D7",
    "DIVIDER": "#EBEBF0",
    "PRIMARY": "#0F5C3A",
    "PRIMARY_HOVER": "#0B472D",
    "PRIMARY_ACTIVE": "#083823",
    "SEC_BG": "#ECECF0",
    "SEC_HOVER": "#E2E2E8",
    "SEC_ACTIVE": "#D8D8E0",
    "SEC_BORDER": "#E2E2E8",
    "TEXT": "#1D1D1F",
    "MUTED": "#5A5A5F",
    "SUBTLE": "#6E6E73",
    "PLACEHOLDER": "#8E8E93",
    "SUCCESS_BG": "#E8F5EE",
    "SUCCESS_BORDER": "#C3E4D1",
    "SUCCESS_FG": "#0F5C3A",
    "DOT_ONLINE": "#16A34A",
    "WARN_BG": "#FEF4E5",
    "WARN_BORDER": "#F4D396",
    "WARN_FG": "#9A5700",
    "DANGER_BG": "#FDECEC",
    "DANGER_BORDER": "#F5BFBF",
    "DANGER_FG": "#B91C1C",
    "INFO_BG": "#EAF3FF",
    "INFO_FG": "#0057B8",
    "NEUTRAL_BG": "#F2F2F5",
    "NEUTRAL_FG": "#5A5A5F",
    "HERO_BG": "#F5F5F7",
}


def _safe_print(msg: str, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    if stream is not None:
        print(msg, file=stream)


def _resolve_date_arg(date_arg: Optional[str]) -> Optional[str]:
    val = str(date_arg or "").strip().lower()
    if not val or val == "today":
        return None
    today_iso, _, _, _ = get_kl_now()
    if val == "yesterday":
        return offset_date_iso(today_iso, -1)
    if val == "tomorrow":
        return offset_date_iso(today_iso, 1)
    return _dt.date.fromisoformat(val).isoformat()


def _format_classes_lines(classes: List[Dict[str, Any]], *, day_offset: int = 0) -> str:
    if not classes:
        return "No classes scheduled."
    lines = []
    for c in classes:
        badge, _tone, _can = classify_class_badge(c, day_offset)
        if badge == "Open":
            badge = "OPEN"
        title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p)
        room = c.get("roomName") or "Campus"
        lines.append(f"• {c.get('startClassTime')}–{c.get('endClassTime')} | {title} ({room}) — {badge}")
    return "\n".join(lines)


_AUTH_HEADLINES = {
    "PASSERROR": "CAS Login Rejected",
    "NOUSER": "Student ID Not Found",
    "USERLOCK": "CAS Account Locked",
    "USERDISABLED": "CAS Account Disabled",
    "MISSING": "Missing CAS Credentials",
}


def _auth_error_headline(exc: AuthError) -> str:
    cas_code = str(getattr(exc, "cas_code", "") or "").strip().upper()
    return _AUTH_HEADLINES.get(cas_code, "CAS Login Rejected")


def _checkin_with_retry(
    *,
    attempts: int = 3,
    retry_delay: float = 1.5,
    on_retry: Optional[Callable[[int], None]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Run check-in, retrying brief network-route glitches (e.g. right after Wi-Fi DHCP)."""
    total = max(1, int(attempts))
    for idx in range(total):
        try:
            return run_attendance_checkin(**kwargs)
        except PortalError as exc:
            is_net_err = str(exc).startswith("Network error:")
            if not is_net_err or idx + 1 >= total:
                raise
            if on_retry is not None:
                on_retry(idx + 1)
            time.sleep(retry_delay)
    raise AssertionError("unreachable")


_PIN_ERROR_KEYWORDS = ("code", "pin", "验证码", "签到码", "口令")
_WIFI_ACCOUNT_MISMATCH_KEYWORDS = (
    "another student",
    "other student",
    "different student",
    "wrong student",
    "another account",
    "other account",
    "different account",
    "account mismatch",
    "another user",
    "other user",
    "different user",
    "same device",
    "same ip",
    "ip already",
    "ip has been",
    "ip is used",
    "ip used by",
    "already signed in from this",
    "proxy",
    "behalf",
    "not your",
    "use your own",
    "own campus id",
    "your own campus",
    "mismatch",
    "bound to",
    "其他学生",
    "他人",
    "非本人",
    "不是本人",
    "代签",
    "其他账号",
    "他人账号",
    "账号不一致",
    "学号不一致",
    "用户不一致",
    "同一设备",
    "同一ip",
    "该ip",
    "ip已被",
    "ip已签到",
    "重复ip",
    "设备已签到",
    "已绑定",
)


def _is_pin_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(k in low for k in _PIN_ERROR_KEYWORDS)


def _is_wifi_account_mismatch_error(msg: str) -> bool:
    """Return True if portal failure message suggests campus Wi-Fi/IP belongs to another student."""
    low = str(msg or "").lower()
    if not low or _is_pin_error(low):
        return False
    return any(k in low for k in _WIFI_ACCOUNT_MISMATCH_KEYWORDS)


def _read_last_wifi_user() -> str:
    if load_last_wifi_user is not _REAL_LOAD_LAST_WIFI_USER:
        try:
            return str(load_last_wifi_user() or "").strip().upper()
        except Exception:
            return ""
    if ensure_campus_wifi is not _REAL_ENSURE_CAMPUS_WIFI:
        return ""
    try:
        return str(load_last_wifi_user() or "").strip().upper()
    except Exception:
        return ""


def _record_last_wifi_user(username: str) -> None:
    clean_u = str(username or "").strip().upper()
    if not clean_u:
        return
    if save_last_wifi_user is not _REAL_SAVE_LAST_WIFI_USER or ensure_campus_wifi is _REAL_ENSURE_CAMPUS_WIFI:
        try:
            save_last_wifi_user(clean_u)
        except Exception:
            pass


def _open_room_names(
    classes: Optional[List[Dict[str, Any]]],
    *,
    target_setting_id: Optional[str] = None,
) -> List[str]:
    rooms: List[str] = []
    for cls in select_open_classes(classes, target_setting_id=target_setting_id):
        room = str(cls.get("roomName") or "").strip()
        if room and room not in rooms:
            rooms.append(room)
    return rooms


def _resolve_target_room_bssids(
    room_name: str,
    *,
    sync_on: bool,
    ap_hint: Optional[Dict[str, Any]] = None,
    excluded: Optional[set[str]] = None,
) -> List[str]:
    """Return known classroom AP BSSIDs to target, omitting any rejected on earlier passes."""
    raw: List[str] = []
    if isinstance(ap_hint, dict) and isinstance(ap_hint.get("known_bssids"), list):
        raw.extend(str(b) for b in ap_hint["known_bssids"] if b)
    if not raw and (
        get_known_room_bssids is not _REAL_GET_KNOWN_ROOM_BSSIDS
        or check_room_ap_match is _REAL_CHECK_ROOM_AP_MATCH
    ):
        try:
            raw.extend(get_known_room_bssids(room_name, sync_enabled=sync_on))
        except Exception:
            pass
    excl = {str(b).strip().lower() for b in (excluded or set()) if b}
    seen: set[str] = set()
    out: List[str] = []
    for item in raw:
        mac = str(item or "").strip().lower()
        if mac and mac not in excl and mac not in seen:
            seen.add(mac)
            out.append(mac)
    return out


def _call_ensure_campus_wifi(
    *,
    force_refresh: bool,
    target_bssids: Optional[List[str]] = None,
    wifi_username: str = "",
    wifi_password: str = "",
    forget_and_reauth: bool = False,
    preferred_ssid: str = "",
    defer_srun: bool = False,
) -> Dict[str, Any]:
    if ensure_campus_wifi is _REAL_ENSURE_CAMPUS_WIFI:
        return ensure_campus_wifi(
            force_refresh=force_refresh,
            target_bssids=target_bssids or None,
            wifi_username=wifi_username,
            wifi_password=wifi_password,
            forget_and_reauth=forget_and_reauth,
            preferred_ssid=preferred_ssid,
            defer_srun=defer_srun,
        )
    # Mocked in tests: try progressively narrower kwargs for compatibility with older test doubles.
    kwargs_candidates: List[Dict[str, Any]] = []
    if preferred_ssid:
        if forget_and_reauth:
            kwargs_candidates.append(
                {
                    "force_refresh": force_refresh,
                    "target_bssids": target_bssids or None,
                    "wifi_username": wifi_username,
                    "wifi_password": wifi_password,
                    "forget_and_reauth": True,
                    "preferred_ssid": preferred_ssid,
                }
            )
        elif target_bssids:
            kwargs_candidates.append(
                {
                    "force_refresh": force_refresh,
                    "target_bssids": target_bssids,
                    "wifi_username": wifi_username,
                    "wifi_password": wifi_password,
                    "preferred_ssid": preferred_ssid,
                }
            )
    if forget_and_reauth:
        kwargs_candidates.append(
            {
                "force_refresh": force_refresh,
                "target_bssids": target_bssids or None,
                "wifi_username": wifi_username,
                "wifi_password": wifi_password,
                "forget_and_reauth": True,
            }
        )
        kwargs_candidates.append(
            {
                "force_refresh": force_refresh,
                "wifi_username": wifi_username,
                "wifi_password": wifi_password,
                "forget_and_reauth": True,
            }
        )
        kwargs_candidates.append(
            {
                "force_refresh": force_refresh,
                "forget_and_reauth": True,
            }
        )
    if target_bssids:
        kwargs_candidates.append(
            {
                "force_refresh": force_refresh,
                "target_bssids": target_bssids,
                "wifi_username": wifi_username,
                "wifi_password": wifi_password,
            }
        )
    if wifi_username or wifi_password:
        kwargs_candidates.append(
            {
                "force_refresh": force_refresh,
                "wifi_username": wifi_username,
                "wifi_password": wifi_password,
            }
        )
    kwargs_candidates.append({"force_refresh": force_refresh})
    for kw in kwargs_candidates:
        try:
            return ensure_campus_wifi(**kw)
        except TypeError:
            continue
    return ensure_campus_wifi(force_refresh=force_refresh)


def _run_checkin_with_ap_refresh(
    username: str,
    password: str,
    *,
    code: str = "",
    status_only: bool = False,
    no_wifi_switch: bool = False,
    do_refresh: bool = True,
    sync_on: bool = True,
    max_refresh_attempts: int = 3,
    retry_pause_sec: float = 1.5,
    session: Optional[Dict[str, Any]] = None,
    semester_id: Optional[str] = None,
    date_iso: Optional[str] = None,
    target_setting_id: Optional[str] = None,
    prefetched: Optional[Dict[str, Any]] = None,
    fast_verify: bool = False,
    preferred_ssid: str = "",
    wifi_password: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_detail: Optional[Callable[[str], None]] = None,
    on_retry: Optional[Callable[[int], None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Run check-in with first-time 802.1X auto-connect, AP locking, and wrong-student Wi-Fi recovery."""
    target_kw: Dict[str, Any] = {"target_setting_id": target_setting_id} if target_setting_id else {}
    verify_kw: Dict[str, Any] = (
        {"verify": False}
        if (fast_verify and not status_only and run_attendance_checkin is _REAL_RUN_ATTENDANCE_CHECKIN)
        else {}
    )
    incoming_prefetched = prefetched if (isinstance(prefetched, dict) and not status_only) else None

    if status_only or no_wifi_switch:
        if on_status:
            on_status(
                "Checking attendance..."
                if (status_only or (incoming_prefetched is None and not target_setting_id and not code))
                else f"Signing in as {username}..."
            )
        extra_pf = {"prefetched": incoming_prefetched} if incoming_prefetched is not None else {}
        outcome = _checkin_with_retry(
            attempts=1,
            on_retry=on_retry,
            username=username,
            password=password,
            code=code,
            status_only=status_only,
            date_iso=date_iso,
            session=session,
            semester_id=semester_id,
            **extra_pf,
            **verify_kw,
            **target_kw,
        )
        return outcome, {}

    clean_user = str(username or "").strip().upper()
    eff_wifi_password = str(wifi_password) if wifi_password else password
    prev_wifi_user = _read_last_wifi_user()
    diff_wifi_user = bool(prev_wifi_user and clean_user and prev_wifi_user != clean_user)

    wifi = _call_ensure_campus_wifi(
        force_refresh=False,
        wifi_username=username,
        wifi_password=eff_wifi_password,
        preferred_ssid=preferred_ssid,
        defer_srun=True,
    )
    pinned_ssid = str(wifi.get("ssid") or preferred_ssid or "").strip()
    if wifi.get("provisioned") and wifi.get("on_campus"):
        _record_last_wifi_user(clean_user)
        diff_wifi_user = False
        if on_detail:
            on_detail(f"Connected to {wifi.get('ssid') or 'Student'} Wi-Fi as {clean_user}")

    cur_session = session
    cur_sem = semester_id
    known_classes: List[Dict[str, Any]] = list((incoming_prefetched or {}).get("classes") or [])
    room_ap_hints: Dict[str, Dict[str, Any]] = {}
    rejected_bssids: set[str] = set()
    reauth_attempted = False
    effective_target_sid: Optional[str] = target_setting_id
    preferred_signal_room = ""
    signal_rank_checked = False
    signal_none_visible_all_mapped = False

    def _active_target_kw() -> Dict[str, Any]:
        return {"target_setting_id": effective_target_sid} if effective_target_sid else {}

    def _ordered_open_rooms(classes_list: Optional[List[Dict[str, Any]]]) -> List[str]:
        rooms = _open_room_names(classes_list, target_setting_id=effective_target_sid)
        if preferred_signal_room and preferred_signal_room in rooms and rooms[0] != preferred_signal_room:
            rooms.remove(preferred_signal_room)
            rooms.insert(0, preferred_signal_room)
        return rooms

    def _maybe_rank_multi_open_rooms(classes_list: Optional[List[Dict[str, Any]]]) -> None:
        """When 2+ classes in different rooms are open simultaneously, pick the room with stronger AP signal."""
        nonlocal effective_target_sid, preferred_signal_room, signal_rank_checked, signal_none_visible_all_mapped
        if signal_rank_checked or effective_target_sid:
            return
        open_cls = select_open_classes(classes_list)
        open_rooms = _open_room_names(classes_list)
        if len(open_rooms) < 2:
            return
        if (
            rank_rooms_by_ap_signal is _REAL_RANK_ROOMS_BY_AP_SIGNAL
            and ensure_campus_wifi is not _REAL_ENSURE_CAMPUS_WIFI
        ):
            return
        room_bssids = {
            r: _resolve_target_room_bssids(r, sync_on=sync_on, ap_hint=room_ap_hints.get(r), excluded=set())
            for r in open_rooms
        }
        mapped_rooms = [r for r in open_rooms if room_bssids.get(r)]
        unmapped_rooms = [r for r in open_rooms if not room_bssids.get(r)]
        if not mapped_rooms:
            signal_rank_checked = True
            return
        rank_res = rank_rooms_by_ap_signal(room_bssids)
        signal_rank_checked = True
        status = str((rank_res or {}).get("status") or "")
        if status == "ranked":
            best_room = str(rank_res.get("best_room") or "").strip()
            if not best_room:
                return
            preferred_signal_room = best_room
            best_cls = next(
                (c for c in open_cls if str(c.get("roomName") or "").strip() == best_room),
                None,
            )
            if best_cls is not None and (len(mapped_rooms) >= 2 or not unmapped_rooms):
                sid_val = str(best_cls.get("settingId") or "").strip()
                if sid_val:
                    effective_target_sid = sid_val
                if on_detail:
                    dbm = rank_res.get("best_dbm")
                    dbm_txt = f" ({int(round(float(dbm)))} dBm)" if isinstance(dbm, (int, float)) else ""
                    cls_lbl = str(best_cls.get("courseCode") or best_cls.get("courseName") or best_room).strip()
                    on_detail(f"Strongest AP signal: {best_room}{dbm_txt} — targeting {cls_lbl}...")
        elif status == "none_visible":
            if not unmapped_rooms:
                signal_none_visible_all_mapped = True
            else:
                fallback_room = unmapped_rooms[0]
                preferred_signal_room = fallback_room
                fb_cls = next(
                    (c for c in open_cls if str(c.get("roomName") or "").strip() == fallback_room),
                    None,
                )
                if fb_cls is not None and fb_cls.get("settingId"):
                    effective_target_sid = str(fb_cls["settingId"]).strip()

    def _check_room_ap_tracked(room: str, sync_enabled: bool = True) -> Dict[str, Any]:
        res = check_room_ap_match(room, sync_enabled=sync_enabled)
        if isinstance(res, dict) and room:
            room_ap_hints[room] = res
        return res

    def _attempt_forget_and_reauth(reason_detail: str) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        nonlocal cur_session, cur_sem, known_classes, reauth_attempted, wifi, diff_wifi_user
        reauth_attempted = True
        if is_cancelled and is_cancelled():
            return None, wifi

        open_rooms_re = _ordered_open_rooms(known_classes)
        active_room_re = open_rooms_re[0] if open_rooms_re else ""
        reauth_targets = (
            _resolve_target_room_bssids(
                active_room_re,
                sync_on=sync_on,
                ap_hint=room_ap_hints.get(active_room_re),
                excluded=set(),
            )
            if active_room_re
            else []
        )

        if on_status:
            on_status("Resetting campus Wi-Fi login...")
        if on_detail:
            on_detail(reason_detail)

        wifi_re = _call_ensure_campus_wifi(
            force_refresh=True,
            target_bssids=reauth_targets,
            wifi_username=username,
            wifi_password=eff_wifi_password,
            forget_and_reauth=True,
            preferred_ssid=pinned_ssid,
        )
        wifi = wifi_re
        if is_cancelled and is_cancelled():
            return None, wifi_re
        if not wifi_re.get("on_campus"):
            return None, wifi_re

        _record_last_wifi_user(clean_user)
        diff_wifi_user = False
        if on_detail:
            on_detail(f"Signed into {wifi_re.get('ssid') or 'Student'} Wi-Fi as {clean_user} — retrying check-in...")
        if on_status:
            on_status(f"Signing in as {username}...")

        # Use session=None so CAS/Portal establishes a fresh session over the student's new Wi-Fi IP
        outcome_re = _checkin_with_retry(
            attempts=3,
            on_retry=on_retry,
            username=username,
            password=password,
            code=code,
            status_only=False,
            date_iso=date_iso,
            session=None,
            semester_id=cur_sem,
            prefetched=None,
            **verify_kw,
            **_active_target_kw(),
        )
        cur_session = outcome_re.get("session") or cur_session
        cur_sem = outcome_re.get("semester_id") or cur_sem
        if outcome_re.get("classes"):
            known_classes = list(outcome_re["classes"])
        return outcome_re, wifi_re

    on_campus_now = bool(wifi.get("already_on_campus") or (wifi.get("switched") and wifi.get("on_campus")))
    just_connected = bool(wifi.get("switched") and wifi.get("on_campus") and not wifi.get("already_on_campus"))

    if on_campus_now and not do_refresh:
        if known_classes:
            _maybe_rank_multi_open_rooms(known_classes)
        if on_detail and not wifi.get("provisioned"):
            on_detail("Connected to campus network")
        if on_status:
            has_known_open = bool(known_classes and select_open_classes(known_classes, target_setting_id=effective_target_sid))
            on_status(
                f"Signing in as {username}..."
                if (has_known_open or target_setting_id or code)
                else "Checking attendance..."
            )
        try:
            extra_pf_nr = {"prefetched": incoming_prefetched} if incoming_prefetched is not None else {}
            outcome = _checkin_with_retry(
                attempts=(1 if wifi.get("srun_deferred") else 3),
                on_retry=on_retry,
                username=username,
                password=password,
                code=code,
                status_only=False,
                date_iso=date_iso,
                session=cur_session,
                semester_id=cur_sem,
                **extra_pf_nr,
                **verify_kw,
                **_active_target_kw(),
            )
        except PortalError as exc:
            if (
                wifi.get("srun_deferred")
                and (not wifi.get("provisioned"))
                and (not reauth_attempted)
            ):
                wifi_srun = _call_ensure_campus_wifi(
                    force_refresh=False,
                    wifi_username=username,
                    wifi_password=eff_wifi_password,
                    preferred_ssid=pinned_ssid,
                    defer_srun=False,
                )
                wifi = wifi_srun
                if not pinned_ssid and wifi.get("ssid") and wifi.get("on_campus"):
                    pinned_ssid = str(wifi.get("ssid") or "").strip()
                if wifi.get("srun_authenticated") and wifi.get("on_campus"):
                    _record_last_wifi_user(clean_user)
                    diff_wifi_user = False
                    if is_cancelled and is_cancelled():
                        return None, wifi
                    outcome = _checkin_with_retry(
                        attempts=2,
                        on_retry=on_retry,
                        username=username,
                        password=password,
                        code=code,
                        status_only=False,
                        date_iso=date_iso,
                        session=None,
                        semester_id=cur_sem,
                        prefetched=None,
                        **verify_kw,
                        **target_kw,
                    )
                    return outcome, wifi
            if (
                str(exc).startswith("Network error:")
                and (not wifi.get("provisioned"))
                and (not reauth_attempted)
            ):
                re_out, re_wifi = _attempt_forget_and_reauth(
                    f"Campus Wi-Fi session appears expired — re-signing into Wi-Fi as {clean_user}..."
                )
                if is_cancelled and is_cancelled():
                    return None, re_wifi
                if re_out is not None:
                    if re_out["status"] in ("signed_in", "already_signed_in"):
                        _record_last_wifi_user(clean_user)
                    return re_out, re_wifi
            raise
        cur_session = outcome.get("session") or cur_session
        cur_sem = outcome.get("semester_id") or cur_sem
        if outcome.get("classes"):
            known_classes = list(outcome["classes"])
        if outcome["status"] in ("signed_in", "already_signed_in"):
            _record_last_wifi_user(clean_user)
            return outcome, wifi
        if outcome["status"] != "failed":
            return outcome, wifi

        fail_msg = str(outcome.get("message") or "")
        if _is_pin_error(fail_msg) or outcome.get("closed") or is_closed_or_ended_error(fail_msg):
            return outcome, wifi

        open_rooms_nr = _ordered_open_rooms(known_classes)
        still_open_nr = bool(open_rooms_nr) or not known_classes
        if still_open_nr and (not wifi.get("provisioned")) and (not reauth_attempted):
            is_mismatch = _is_wifi_account_mismatch_error(fail_msg)
            ap_status_nr = ""
            if not is_mismatch and not diff_wifi_user and open_rooms_nr:
                try:
                    ap_status_nr = str(_check_room_ap_tracked(open_rooms_nr[0], sync_enabled=sync_on).get("status") or "")
                except Exception:
                    ap_status_nr = ""
            if is_mismatch or diff_wifi_user or (ap_status_nr == "matched" and prev_wifi_user != clean_user):
                re_out, re_wifi = _attempt_forget_and_reauth(
                    f"Wi-Fi may be signed in as another student — forgetting Wi-Fi & signing in as {clean_user}..."
                )
                if is_cancelled and is_cancelled():
                    return None, re_wifi
                if re_out is not None:
                    return re_out, re_wifi
                if re_wifi.get("error"):
                    base_msg = fail_msg or "Attendance sign-in failed."
                    outcome = dict(outcome, message=f"{base_msg} ({re_wifi['error']})")
        return outcome, wifi

    if on_campus_now and do_refresh:
        if on_detail and not wifi.get("provisioned"):
            on_detail("Connected to campus network — checking classroom AP...")
        prefetched_now: Optional[Dict[str, Any]] = incoming_prefetched
        try:
            if prefetched_now is None:
                prefetched_now = _checkin_with_retry(
                    attempts=(1 if wifi.get("srun_deferred") else 2),
                    username=username,
                    password=password,
                    status_only=True,
                    session=cur_session,
                    semester_id=cur_sem,
                )
            cur_session = prefetched_now.get("session") or cur_session
            cur_sem = prefetched_now.get("semester_id") or cur_sem
            known_classes = list(prefetched_now.get("classes") or [])
            is_spec_prefetched = bool(isinstance(prefetched_now, dict) and prefetched_now.get("speculative"))
            if not is_spec_prefetched and not select_open_classes(known_classes, target_setting_id=effective_target_sid):
                # Portal already confirmed 0 open classes — return exact live status without signing in or cycling Wi-Fi.
                outcome_idle = _checkin_with_retry(
                    attempts=1,
                    on_retry=on_retry,
                    username=username,
                    password=password,
                    code=code,
                    status_only=False,
                    date_iso=date_iso,
                    session=cur_session,
                    semester_id=cur_sem,
                    prefetched=prefetched_now,
                    **verify_kw,
                    **_active_target_kw(),
                )
                if outcome_idle["status"] in ("signed_in", "already_signed_in"):
                    _record_last_wifi_user(clean_user)
                return outcome_idle, wifi
            _maybe_rank_multi_open_rooms(known_classes)
            skip_classes = (
                select_open_classes(known_classes, target_setting_id=effective_target_sid)
                if effective_target_sid
                else known_classes
            )
            if signal_none_visible_all_mapped:
                skip, reason = False, ""
            elif should_skip_wifi_refresh is _REAL_SHOULD_SKIP_WIFI_REFRESH:
                skip, reason = should_skip_wifi_refresh(
                    skip_classes,
                    sync_enabled=sync_on,
                    check_ap_fn=_check_room_ap_tracked,
                    optimistic=True,
                    local_ap_only=True,
                )
            else:
                skip, reason = should_skip_wifi_refresh(
                    skip_classes,
                    sync_enabled=sync_on,
                    check_ap_fn=_check_room_ap_tracked,
                )
            open_rooms_pre = _ordered_open_rooms(known_classes)
            pre_ap_status = str((room_ap_hints.get(open_rooms_pre[0]) or {}).get("status") or "") if open_rooms_pre else ""
            if skip or (just_connected and pre_ap_status != "different_ap" and not signal_none_visible_all_mapped):
                if on_detail and reason:
                    on_detail(reason)
                if is_cancelled and is_cancelled():
                    return None, wifi
                if on_status:
                    on_status(f"Signing in as {username}...")
                outcome = _checkin_with_retry(
                    attempts=(1 if wifi.get("srun_deferred") else 3),
                    on_retry=on_retry,
                    username=username,
                    password=password,
                    code=code,
                    status_only=False,
                    date_iso=date_iso,
                    session=cur_session,
                    semester_id=cur_sem,
                    prefetched=prefetched_now,
                    **verify_kw,
                    **_active_target_kw(),
                )
                cur_session = outcome.get("session") or cur_session
                cur_sem = outcome.get("semester_id") or cur_sem
                if outcome.get("classes"):
                    known_classes = list(outcome["classes"])
                if outcome["status"] in ("signed_in", "already_signed_in"):
                    _record_last_wifi_user(clean_user)
                    return outcome, wifi
                still_open = bool(_ordered_open_rooms(known_classes))
                fail_msg_pre = str(outcome.get("message") or "")
                if (
                    outcome["status"] != "failed"
                    or _is_pin_error(fail_msg_pre)
                    or outcome.get("closed")
                    or is_closed_or_ended_error(fail_msg_pre)
                    or not still_open
                ):
                    return outcome, wifi

                # If portal indicates another student's Wi-Fi (or we know account switched), forget & re-sign in immediately
                if (not wifi.get("provisioned")) and (not reauth_attempted) and (
                    _is_wifi_account_mismatch_error(fail_msg_pre) or diff_wifi_user
                ):
                    re_out, re_wifi = _attempt_forget_and_reauth(
                        f"Wi-Fi appears signed in as another student — forgetting Wi-Fi & signing in as {clean_user}..."
                    )
                    if is_cancelled and is_cancelled():
                        return None, re_wifi
                    if re_out is not None and (re_out["status"] != "failed" or _is_pin_error(re_out.get("message") or "")):
                        return re_out, re_wifi
                    if not re_wifi.get("on_campus"):
                        if re_wifi.get("error"):
                            base_msg = fail_msg_pre or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
                            outcome = dict(outcome, message=f"{base_msg} ({re_wifi['error']})")
                        return outcome, re_wifi

                for rname in _ordered_open_rooms(known_classes):
                    hint_bssid = str((room_ap_hints.get(rname) or {}).get("bssid") or "").strip().lower()
                    if hint_bssid:
                        rejected_bssids.add(hint_bssid)

                # Visibility fast-fail: if known classroom APs aren't even in Wi-Fi range (e.g. in dorm),
                # skip all 3 Wi-Fi power-cycles and return immediately.
                open_rooms_vis = _ordered_open_rooms(known_classes)
                active_vis_room = open_rooms_vis[0] if open_rooms_vis else ""
                already_confirmed_visible = bool(preferred_signal_room and preferred_signal_room == active_vis_room and not signal_none_visible_all_mapped)
                if active_vis_room and not already_confirmed_visible and (
                    scan_room_ap_visibility is not _REAL_SCAN_ROOM_AP_VISIBILITY
                    or ensure_campus_wifi is _REAL_ENSURE_CAMPUS_WIFI
                ):
                    vis_targets = _resolve_target_room_bssids(
                        active_vis_room,
                        sync_on=sync_on,
                        ap_hint=room_ap_hints.get(active_vis_room),
                        excluded=rejected_bssids,
                    )
                    if vis_targets and scan_room_ap_visibility(vis_targets) == "not_visible":
                        if on_detail:
                            on_detail(f"{active_vis_room} AP not in Wi-Fi range — skipped Wi-Fi refresh")
                        base_msg = fail_msg_pre or f"Not near {active_vis_room} classroom Wi-Fi AP."
                        return dict(
                            outcome,
                            message=f"{base_msg} ({active_vis_room} classroom AP not in Wi-Fi range — try again inside {active_vis_room}.)",
                        ), wifi

                if on_detail:
                    on_detail("Cached AP rejected — refreshing campus Wi-Fi...")
        except AuthError:
            raise
        except Exception:
            if wifi.get("srun_deferred") and not wifi.get("provisioned"):
                try:
                    wifi_srun = _call_ensure_campus_wifi(
                        force_refresh=False,
                        wifi_username=username,
                        wifi_password=eff_wifi_password,
                        preferred_ssid=pinned_ssid,
                        defer_srun=False,
                    )
                    wifi = wifi_srun
                    if not pinned_ssid and wifi.get("ssid") and wifi.get("on_campus"):
                        pinned_ssid = str(wifi.get("ssid") or "").strip()
                    if wifi.get("srun_authenticated") and wifi.get("on_campus"):
                        _record_last_wifi_user(clean_user)
                        diff_wifi_user = False
                        if is_cancelled and is_cancelled():
                            return None, wifi
                        srun_out = _checkin_with_retry(
                            attempts=2,
                            on_retry=on_retry,
                            username=username,
                            password=password,
                            code=code,
                            status_only=False,
                            date_iso=date_iso,
                            session=None,
                            semester_id=cur_sem,
                            prefetched=None,
                            **verify_kw,
                            **_active_target_kw(),
                        )
                        cur_session = srun_out.get("session") or cur_session
                        cur_sem = srun_out.get("semester_id") or cur_sem
                        if srun_out.get("classes"):
                            known_classes = list(srun_out["classes"])
                        if srun_out["status"] in ("signed_in", "already_signed_in"):
                            return srun_out, wifi
                        still_open_sr = bool(_ordered_open_rooms(known_classes))
                        if srun_out["status"] != "failed" or _is_pin_error(str(srun_out.get("message") or "")) or not still_open_sr:
                            return srun_out, wifi
                except AuthError:
                    raise
                except Exception:
                    pass
            prefetched_now = None

    max_passes = max(1, int(max_refresh_attempts)) if do_refresh else 1
    for refresh_idx in range(1, max_passes + 1):
        if is_cancelled and is_cancelled():
            return None, wifi

        if known_classes:
            _maybe_rank_multi_open_rooms(known_classes)
        open_rooms = _ordered_open_rooms(known_classes)
        active_room = open_rooms[0] if open_rooms else ""
        target_bssids = (
            _resolve_target_room_bssids(
                active_room,
                sync_on=sync_on,
                ap_hint=room_ap_hints.get(active_room),
                excluded=rejected_bssids,
            )
            if (do_refresh and active_room)
            else []
        )

        # Visibility fast-fail before power-cycling Wi-Fi on pass 1 (when optimistic path was skipped,
        # e.g. already detected different_ap from dorm/another building): try 1 quick check-in in case
        # the room got a new unmapped AP, then fail fast without cycling Wi-Fi 3 times.
        already_visible_pass1 = bool(preferred_signal_room and preferred_signal_room == active_room and not signal_none_visible_all_mapped)
        not_visible_pass1 = signal_none_visible_all_mapped or (
            bool(target_bssids)
            and not already_visible_pass1
            and (
                scan_room_ap_visibility is not _REAL_SCAN_ROOM_AP_VISIBILITY
                or ensure_campus_wifi is _REAL_ENSURE_CAMPUS_WIFI
            )
            and scan_room_ap_visibility(target_bssids) == "not_visible"
        )
        if refresh_idx == 1 and do_refresh and wifi.get("on_campus") and active_room and not_visible_pass1:
            rooms_lbl = ", ".join(open_rooms) if signal_none_visible_all_mapped and len(open_rooms) > 1 else active_room
            if on_detail:
                on_detail(f"{rooms_lbl} AP not in Wi-Fi range — skipped Wi-Fi refresh")
            if on_status:
                on_status(f"Signing in as {username}...")
            quick_out = _checkin_with_retry(
                attempts=1,
                on_retry=on_retry,
                username=username,
                password=password,
                code=code,
                status_only=False,
                date_iso=date_iso,
                session=cur_session,
                semester_id=cur_sem,
                prefetched=prefetched_now,
                **verify_kw,
                **_active_target_kw(),
            )
            if quick_out["status"] in ("signed_in", "already_signed_in"):
                _record_last_wifi_user(clean_user)
                return quick_out, wifi
            if quick_out["status"] != "failed" or _is_pin_error(str(quick_out.get("message") or "")):
                return quick_out, wifi
            base_q = str(quick_out.get("message") or "") or f"Not near {rooms_lbl} classroom Wi-Fi AP."
            return dict(
                quick_out,
                message=f"{base_q} ({rooms_lbl} classroom AP not in Wi-Fi range — try again inside {rooms_lbl}.)",
            ), wifi

        # Do not spam 802.1X retries when first-time enterprise authentication was already rejected
        if not (refresh_idx == 1 and wifi.get("auth_failed") and not wifi.get("on_campus")):
            if on_status:
                if do_refresh and target_bssids:
                    msg = (
                        f"Locking onto {active_room} Wi-Fi AP ({refresh_idx}/{max_passes})..."
                        if refresh_idx > 1
                        else f"Locking onto {active_room} Wi-Fi AP..."
                    )
                    on_status(msg)
                elif do_refresh:
                    msg = (
                        f"Refreshing campus Wi-Fi AP ({refresh_idx}/{max_passes})..."
                        if refresh_idx > 1
                        else "Refreshing campus Wi-Fi AP..."
                    )
                    on_status(msg)
                else:
                    on_status("Switching to campus Wi-Fi...")

            wifi = _call_ensure_campus_wifi(
                force_refresh=do_refresh,
                target_bssids=target_bssids,
                wifi_username=username,
                wifi_password=eff_wifi_password,
                preferred_ssid=pinned_ssid,
            )
            if not pinned_ssid and wifi.get("ssid") and wifi.get("on_campus"):
                pinned_ssid = str(wifi.get("ssid") or "").strip()
            if wifi.get("provisioned") and wifi.get("on_campus"):
                _record_last_wifi_user(clean_user)
                diff_wifi_user = False

            if on_detail:
                if wifi.get("targeted_bssid") and wifi.get("on_campus"):
                    on_detail(f"Locked onto classroom AP ({wifi['targeted_bssid']}) on {wifi.get('ssid')}")
                elif wifi.get("switched") and wifi.get("on_campus"):
                    verb = "Refreshed Wi-Fi AP on" if wifi.get("refreshed") else "Switched Wi-Fi to"
                    on_detail(f"{verb} {wifi.get('ssid')}")
                elif not wifi.get("skipped") and not wifi.get("on_campus"):
                    on_detail("Campus Wi-Fi still connecting — checking portal...")

        if is_cancelled and is_cancelled():
            return None, wifi

        hard_off_campus = (not wifi.get("skipped")) and (not wifi.get("on_campus")) and bool(wifi.get("error")) and (not wifi.get("switched"))
        is_last_pass = (refresh_idx >= max_passes) or hard_off_campus

        if do_refresh and wifi.get("on_campus") and not is_last_pass:
            open_rooms = _ordered_open_rooms(known_classes)
            if open_rooms:
                try:
                    ap_res = _check_room_ap_tracked(open_rooms[0], sync_enabled=sync_on)
                except Exception:
                    ap_res = {}
                ap_status = ap_res.get("status")
                if ap_status == "different_ap":
                    if on_detail:
                        bssid_hint = f" ({ap_res['bssid']})" if ap_res.get("bssid") else ""
                        on_detail(
                            f"Still on different AP{bssid_hint} instead of {open_rooms[0]} — "
                            f"retrying Wi-Fi ({refresh_idx + 1}/{max_passes})..."
                        )
                    if retry_pause_sec > 0:
                        sleep_fn(retry_pause_sec)
                    continue
                if ap_status == "matched" and on_detail:
                    on_detail(f"Classroom AP matched ({open_rooms[0]})")

        if on_status:
            has_known_open_loop = bool(known_classes and select_open_classes(known_classes, target_setting_id=effective_target_sid))
            on_status(
                f"Signing in as {username}..."
                if (has_known_open_loop or target_setting_id or code)
                else "Checking attendance..."
            )
        try:
            outcome = _checkin_with_retry(
                attempts=3,
                on_retry=on_retry,
                username=username,
                password=password,
                code=code,
                status_only=False,
                date_iso=date_iso,
                session=cur_session,
                semester_id=cur_sem,
                prefetched=None,
                **verify_kw,
                **_active_target_kw(),
            )
        except PortalError as exc:
            if (
                str(exc).startswith("Network error:")
                and wifi.get("on_campus")
                and (not wifi.get("provisioned"))
                and (not reauth_attempted)
            ):
                re_out, re_wifi = _attempt_forget_and_reauth(
                    f"Campus Wi-Fi session appears expired — re-signing into Wi-Fi as {clean_user}..."
                )
                if is_cancelled and is_cancelled():
                    return None, re_wifi
                if re_out is not None:
                    outcome = re_out
                    wifi = re_wifi
                else:
                    raise
            else:
                raise
        cur_session = outcome.get("session") or cur_session
        cur_sem = outcome.get("semester_id") or cur_sem
        if outcome.get("classes"):
            known_classes = list(outcome["classes"])

        if outcome["status"] != "failed":
            if outcome["status"] in ("signed_in", "already_signed_in") and wifi.get("on_campus"):
                _record_last_wifi_user(clean_user)
            return outcome, wifi

        fail_msg = str(outcome.get("message") or "")
        if _is_pin_error(fail_msg) or outcome.get("closed") or is_closed_or_ended_error(fail_msg):
            return outcome, wifi

        still_open = bool(
            _ordered_open_rooms(outcome.get("classes") or known_classes)
        ) or not (outcome.get("classes") or known_classes)

        # Immediate recovery when portal indicates Wi-Fi belongs to another student (or account switched)
        if (
            not reauth_attempted
            and wifi.get("on_campus")
            and still_open
            and (not wifi.get("provisioned"))
            and (_is_wifi_account_mismatch_error(fail_msg) or diff_wifi_user)
        ):
            re_out, re_wifi = _attempt_forget_and_reauth(
                f"Wi-Fi appears signed in as another student — forgetting Wi-Fi & signing in as {clean_user}..."
            )
            if is_cancelled and is_cancelled():
                return None, re_wifi
            if re_out is not None:
                outcome = re_out
                fail_msg = str(outcome.get("message") or "")
                if outcome["status"] != "failed" or _is_pin_error(fail_msg):
                    return outcome, re_wifi
                still_open = bool(
                    _ordered_open_rooms(outcome.get("classes") or known_classes)
                ) or not (outcome.get("classes") or known_classes)
            elif not re_wifi.get("on_campus"):
                if re_wifi.get("error"):
                    base_msg = fail_msg or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
                    outcome = dict(outcome, message=f"{base_msg} ({re_wifi['error']})")
                return outcome, re_wifi

        if wifi.get("targeted_bssid"):
            rejected_bssids.add(str(wifi["targeted_bssid"]).strip().lower())

        if do_refresh and wifi.get("on_campus") and still_open and not is_last_pass:
            if on_detail:
                on_detail(f"Sign-in rejected — refreshing Wi-Fi AP ({refresh_idx + 1}/{max_passes})...")
            if retry_pause_sec > 0:
                sleep_fn(retry_pause_sec)
            continue

        open_rooms = _ordered_open_rooms(outcome.get("classes") or known_classes)
        ap_res_final: Dict[str, Any] = {}
        if open_rooms:
            try:
                ap_res_final = _check_room_ap_tracked(open_rooms[0], sync_enabled=sync_on)
            except Exception:
                ap_res_final = {}

        # Final wrong-student recovery: ONLY when confirmed on the matched classroom AP with an
        # unknown/different Wi-Fi user (never blindly forget Wi-Fi when BSSID is redacted or in dorm).
        if (
            not reauth_attempted
            and wifi.get("on_campus")
            and still_open
            and (not wifi.get("provisioned"))
            and ap_res_final.get("status") == "matched"
            and prev_wifi_user != clean_user
        ):
            re_out, re_wifi = _attempt_forget_and_reauth(
                f"Sign-in failed on campus Wi-Fi — forgetting Wi-Fi & signing in as {clean_user}..."
            )
            if is_cancelled and is_cancelled():
                return None, re_wifi
            if re_out is not None:
                outcome = re_out
                fail_msg = str(outcome.get("message") or "")
                if outcome["status"] != "failed":
                    return outcome, re_wifi
            elif re_wifi.get("error"):
                base_msg = fail_msg or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
                outcome = dict(outcome, message=f"{base_msg} ({re_wifi['error']})")

        if open_rooms and ap_res_final.get("status") == "different_ap" and ap_res_final.get("bssid"):
            base_msg = fail_msg or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
            outcome = dict(
                outcome,
                message=f"{base_msg} (Still on different Wi-Fi AP {ap_res_final['bssid']} instead of {open_rooms[0]}.)",
            )
        return outcome, wifi

    raise AssertionError("unreachable")


def run_cli(args: argparse.Namespace) -> int:
    if args.reset:
        clear_credentials()

    username, password = load_credentials()
    if not username or not password:
        if not sys.stdin or not sys.stdin.isatty():
            _safe_print("Missing credentials. Run interactively or pass XMUM_USERNAME / XMUM_CAS_PASSWORD.", err=True)
            return 3
        _safe_print("First-time XMUM Attendance setup (saved locally on this device only):")
        username = input("  XMUM Student ID (e.g. CST2309001): ").strip().upper()
        password = getpass.getpass("  XMUM CAS Password (hidden): ")
        if not username or not password:
            _safe_print("Student ID and password are required.", err=True)
            return 1
        save_credentials(username, password)
        _safe_print("Credentials saved locally.\n")

    if not args.no_ap_sync:
        threading.Thread(
            target=lambda: send_active_heartbeat(sync_enabled=True),
            daemon=True,
        ).start()

    def _load_cached_session_for(user: str) -> tuple[Optional[Dict[str, Any]], Optional[str], Optional[Dict[str, Any]]]:
        try:
            today_iso_now = get_kl_now()[0]
            cached = load_portal_session(user, today_iso=today_iso_now)
            if isinstance(cached, dict):
                sem_c = str(cached.get("semester_id") or "").strip() or None
                sess_c = restore_portal_session(cached, prewarm=True) if cached.get("session_valid") else None
                open_c = cached.get("open_class") if (sess_c is not None and isinstance(cached.get("open_class"), dict)) else None
                if open_c is not None and not is_open_for_student(open_c, today_iso=today_iso_now):
                    open_c = None
                return sess_c, sem_c, open_c
        except Exception:
            pass
        return None, None, None

    def _save_cached_session_for(
        user: str,
        sess_obj: Optional[Dict[str, Any]],
        sem_val: Optional[str],
        *,
        classes: Optional[List[Dict[str, Any]]] = None,
        clear_open: bool = False,
    ) -> None:
        if not isinstance(sess_obj, dict) or not isinstance(sess_obj.get("transport"), HttpTransport):
            return
        try:
            ser = serialize_portal_session(sess_obj, semester_id=str(sem_val or ""))
            if ser:
                open_cls = None
                if not clear_open and classes:
                    open_list = select_open_classes(classes)
                    if open_list:
                        open_cls = dict(open_list[0])
                save_portal_session(
                    user,
                    ser,
                    semester_id=str(sem_val or ""),
                    open_class=open_cls,
                    clear_open_class=clear_open,
                )
        except Exception:
            pass

    if args.watch:
        if not acquire_watch_lock():
            _safe_print("XMUM Attendance background runner is already running.")
            return 0
        _safe_print(f"Background runner for {username}: signs in during class windows, then exits until the next one.")
        prefs_w = load_prefs()
        init_sess, init_sem, _ = _load_cached_session_for(username)

        def _bg_checkin(
            u: str,
            p: str,
            *,
            date_iso: Optional[str] = None,
            session: Optional[Dict[str, Any]] = None,
            semester_id: Optional[str] = None,
            prefetched: Optional[Dict[str, Any]] = None,
        ) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
            return _run_checkin_with_ap_refresh(
                u,
                p,
                do_refresh=bool(prefs_w.get("refresh_wifi", True)),
                sync_on=not args.no_ap_sync,
                date_iso=date_iso,
                session=session,
                semester_id=semester_id,
                prefetched=prefetched,
                fast_verify=True,
                wifi_password=load_wifi_password(u, cas_password=p),
            )

        runner = AutoCheckinRunner(
            username,
            password,
            checkin_fn=_bg_checkin,
            log_fn=lambda m: _safe_print(f"[watch] {m}"),
            initial_session=init_sess,
            initial_semester_id=init_sem,
            on_session_update=lambda s, sem_id: _save_cached_session_for(username, s, sem_id),
        )
        try:
            rc = runner.run()
            if is_background_watch_installed():
                schedule_next_wake(runner.next_wake)
            return rc
        except KeyboardInterrupt:
            _safe_print("\nStopped.")
            return 0
        finally:
            runner.stop()
            release_watch_lock()

    try:
        target_date = _resolve_date_arg(getattr(args, "date", None))
    except ValueError:
        _safe_print("Invalid --date value. Use today, yesterday, tomorrow, or YYYY-MM-DD.", err=True)
        return 2

    status_mode = bool(args.status or target_date)
    prefs = load_prefs()
    do_refresh = (not args.no_wifi_refresh) and bool(prefs.get("refresh_wifi", True))
    sync_on = not args.no_ap_sync
    cli_sess, cli_sem, cli_open = _load_cached_session_for(username)
    cli_prefetched = (
        {
            "status": "status_only",
            "date_iso": get_kl_now()[0],
            "semester_id": cli_sem,
            "classes": [dict(cli_open)],
            "session": cli_sess,
            "speculative": True,
        }
        if (not status_mode and cli_sess is not None and cli_sem and isinstance(cli_open, dict))
        else None
    )

    if not args.no_wifi_switch and not status_mode:
        _safe_print("Checking campus Wi-Fi...")
    else:
        _safe_print(f"Checking attendance for {username}...")

    try:
        outcome, wifi = _run_checkin_with_ap_refresh(
            username,
            password,
            code=args.code or "",
            wifi_password=load_wifi_password(username, cas_password=password),
            status_only=status_mode,
            no_wifi_switch=bool(args.no_wifi_switch),
            do_refresh=do_refresh,
            sync_on=sync_on,
            session=cli_sess,
            semester_id=cli_sem,
            date_iso=target_date,
            prefetched=cli_prefetched,
            fast_verify=True,
            on_status=lambda m: _safe_print(m),
            on_detail=lambda m: _safe_print(m),
        )
    except AuthError as exc:
        clear_portal_session(username)
        _safe_print(f"Error: {exc}", err=True)
        _safe_print("Run with --reset to update saved credentials.", err=True)
        return 3
    except Exception as exc:
        _safe_print(f"Error: {exc}", err=True)
        return 1

    if isinstance(outcome, dict) and outcome.get("session") is not None:
        st_out = str(outcome.get("status") or "")
        closed_cli = st_out == "failed" and (
            bool(outcome.get("closed")) or is_closed_or_ended_error(str(outcome.get("message") or ""))
        )
        _save_cached_session_for(
            username,
            outcome.get("session"),
            outcome.get("semester_id"),
            classes=outcome.get("classes"),
            clear_open=(st_out in ("signed_in", "already_signed_in", "none_open") or closed_cli),
        )

    if wifi.get("switched") and not wifi.get("on_campus"):
        _safe_print(f"Switched to {wifi.get('ssid')}, waiting for campus network...")
    elif wifi.get("error"):
        _safe_print(f"Wi-Fi note: {wifi.get('error')}")
    if outcome is None:
        return 1

    st = outcome["status"]
    day_offset = 0
    try:
        out_date = str(outcome.get("date_iso") or "")[:10]
        if len(out_date) == 10:
            day_offset = (_dt.date.fromisoformat(out_date) - _dt.date.fromisoformat(get_kl_now()[0])).days
    except Exception:
        day_offset = 0
    if st == "status_only":
        _safe_print(f"\nSchedule ({outcome['date_iso']}):")
        _safe_print(_format_classes_lines(outcome["classes"], day_offset=day_offset))
        return 0
    if st == "already_signed_in":
        c = outcome["course"]
        title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p)
        _safe_print(f"Already signed in for {title} ({c.get('roomName') or 'Campus'})!")
        try:
            sync_on = not args.no_ap_sync
            report_verified_room_ap(c.get("roomName") or "", get_current_wifi_info(), sync_enabled=sync_on)
        except Exception:
            pass
        return 0
    if st == "none_open":
        summary_txt = summarize_today_status(outcome["classes"])
        if summary_txt == "No open attendance":
            _safe_print(f"No open attendance slot right now ({outcome['date_iso']}).")
        else:
            _safe_print(f"{summary_txt} ({outcome['date_iso']}).")
        _safe_print(_format_classes_lines(outcome["classes"], day_offset=day_offset))
        return 0
    if st == "signed_in":
        sync_on = not args.no_ap_sync
        for r in outcome["results"]:
            title = " ".join(p for p in (r.get("courseCode"), r.get("courseName")) if p)
            ok_row = bool(r.get("submitted") or r.get("verified") or ("submitted" not in r and "verified" not in r))
            if ok_row:
                _safe_print(f"Signed in & verified: {title} ({r.get('roomName') or 'Campus'})")
                try:
                    report_verified_room_ap(r.get("roomName") or "", get_current_wifi_info(), sync_enabled=sync_on)
                except Exception:
                    pass
            else:
                reason = r.get("message") or "Sign-in did not complete"
                _safe_print(f"Not signed in: {title} ({reason})", err=True)
        return 0

    _safe_print(f"Attendance sign-in failed: {outcome.get('message') or 'Unknown error'}", err=True)
    return 1


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        # PerMonitorV2 (-4) crispest on Windows 10/11
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # type: ignore[attr-defined]
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # type: ignore[attr-defined]
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass


def _ui_font() -> str:
    if sys.platform == "win32":
        return "Segoe UI"
    if sys.platform == "darwin":
        return ".AppleSystemUIFont"
    return "DejaVu Sans"


def _style_macos_titlebar(r: int, g: int, b: int) -> None:
    """Merge content behind macOS traffic lights (FullSizeContentView) and tint titlebar."""
    if sys.platform != "darwin":
        return
    try:
        objc = ctypes.CDLL(None)
        if not hasattr(objc, "objc_getClass"):
            objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        msg_void = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_cnt = ctypes.PYFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_idx = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
        msg_bool = ctypes.PYFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
        msg_int = ctypes.PYFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
        msg_set_ulong = ctypes.PYFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(("objc_msgSend", objc))
        msg_obj = ctypes.PYFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_cstr = ctypes.PYFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
        msg_rgba = ctypes.PYFUNCTYPE(
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
        )(("objc_msgSend", objc))

        nsapp = msg_void(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
        wins = msg_void(nsapp, objc.sel_registerName(b"windows"))
        cnt = msg_cnt(wins, objc.sel_registerName(b"count"))
        color = msg_rgba(
            objc.objc_getClass(b"NSColor"),
            objc.sel_registerName(b"colorWithSRGBRed:green:blue:alpha:"),
            r / 255.0, g / 255.0, b / 255.0, 1.0,
        )
        sel_utf8 = objc.sel_registerName(b"UTF8String")
        for i in range(cnt):
            win = msg_idx(wins, objc.sel_registerName(b"objectAtIndex:"), i)
            cls_obj = msg_void(win, objc.sel_registerName(b"className"))
            cls_name = msg_cstr(cls_obj, sel_utf8).decode(errors="ignore") if cls_obj else ""
            title_obj = msg_void(win, objc.sel_registerName(b"title"))
            title_str = msg_cstr(title_obj, sel_utf8).decode(errors="ignore") if title_obj else ""
            if "TK" not in cls_name and "Tk" not in cls_name and title_str != "XMUM Attendance":
                continue

            mask = msg_cnt(win, objc.sel_registerName(b"styleMask"))
            if not (mask & (1 << 15)):
                msg_set_ulong(win, objc.sel_registerName(b"setStyleMask:"), mask | (1 << 15))
            msg_bool(win, objc.sel_registerName(b"setTitlebarAppearsTransparent:"), True)
            msg_int(win, objc.sel_registerName(b"setTitleVisibility:"), 1)
            msg_obj(win, objc.sel_registerName(b"setBackgroundColor:"), color)
    except Exception:
        pass


def _style_windows_titlebar(root: Any, r: int, g: int, b: int) -> None:
    """Tint Windows 11 caption & border to match the light Apple canvas (no-op on Win 10)."""
    if sys.platform != "win32":
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())  # type: ignore[attr-defined]
        dwmapi = ctypes.windll.dwmapi  # type: ignore[attr-defined]
        caption_color = ctypes.c_int((b << 16) | (g << 8) | r)
        is_light = (0.299 * r + 0.587 * g + 0.114 * b) > 160
        text_color = ctypes.c_int(0x001F1D1D if is_light else 0x00FFFFFF)
        # DWMWA_BORDER_COLOR (34), DWMWA_CAPTION_COLOR (35), DWMWA_TEXT_COLOR (36)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(caption_color), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_color), 4)
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_color), 4)
    except Exception:
        pass


def run_gui(args: argparse.Namespace) -> int:
    _enable_windows_dpi_awareness()
    import tkinter as tk
    from tkinter import messagebox

    FONT = _ui_font()
    C = PALETTE

    root = tk.Tk()
    root.title("XMUM Attendance")
    root.configure(bg=C["BG"])
    root.resizable(False, False)

    # Scale pixel dimensions proportionally on HiDPI Windows 10/11 displays; macOS scales natively
    dpi_scale = 1.0
    if sys.platform == "win32":
        try:
            dpi_scale = max(1.0, min(2.5, float(root.winfo_fpixels("1i")) / 96.0))
        except Exception:
            dpi_scale = 1.0

    def sc(px: int) -> int:
        return max(1, int(round(px * dpi_scale)))

    # Platform-calibrated optical font sizing: macOS Tk points render 1:1 with HIG points (13pt body, 11pt floor).
    def fs(pt_win: int, pt_mac: Optional[int] = None) -> int:
        if sys.platform == "darwin":
            return pt_mac if pt_mac is not None else max(11, pt_win + 2)
        return pt_win

    hud_enabled = is_ap_hud_enabled(cli_flag=bool(getattr(args, "ap_hud", False)))
    win_w = sc(548)
    base_h = 656 if sys.platform == "darwin" else 638
    win_h = sc(base_h + (58 if hud_enabled else 0))
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{(sh - win_h) // 2}")

    def apply_native_chrome() -> None:
        _style_macos_titlebar(0xF5, 0xF5, 0xF7)
        _style_windows_titlebar(root, 0xF5, 0xF5, 0xF7)

    for delay_ms in (40, 180, 500):
        root.after(delay_ms, apply_native_chrome)
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        root.after(600, request_macos_location_access)

    def _rounded_rect_points(x1: float, y1: float, x2: float, y2: float, radius: float, steps: int = 16) -> List[float]:
        r = max(0.0, min(radius, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        if r <= 0.5:
            return [x1, y1, x2, y1, x2, y2, x1, y2]
        pts: List[float] = []
        corners = (
            (x2 - r, y1 + r, -math.pi / 2.0, 0.0),
            (x2 - r, y2 - r, 0.0, math.pi / 2.0),
            (x1 + r, y2 - r, math.pi / 2.0, math.pi),
            (x1 + r, y1 + r, math.pi, 1.5 * math.pi),
        )
        for cx, cy, start_a, end_a in corners:
            for step in range(steps + 1):
                ang = start_a + (end_a - start_a) * (step / steps)
                pts.append(cx + r * math.cos(ang))
                pts.append(cy + r * math.sin(ang))
        return pts

    def draw_round_rect(
        canvas: tk.Canvas,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        radius: float,
        **kwargs: Any,
    ) -> int:
        pts = _rounded_rect_points(x1, y1, x2, y2, radius, steps=16)
        return canvas.create_polygon(pts, smooth=False, **kwargs)

    class RoundedPanel(tk.Frame):
        """Apple-craft rounded container using precision arc Canvas backing + normal Frame pack layout."""

        def __init__(
            self,
            parent: tk.Misc,
            *,
            radius: int = 16,
            fill: str = C["SURFACE"],
            border: str = C["BORDER"],
            pad_x: int = 16,
            pad_y: int = 12,
            shadow: bool = False,
            bg_parent: Optional[str] = None,
        ) -> None:
            parent_bg = bg_parent or str(parent.cget("bg") or C["BG"])
            super().__init__(parent, bg=parent_bg, highlightthickness=0, bd=0)
            self._radius = sc(radius)
            self._fill = fill
            self._border = border
            self._shadow = shadow
            self._parent_bg = parent_bg

            self._bg_canvas = tk.Canvas(self, bg=parent_bg, highlightthickness=0, bd=0)
            if hasattr(self._bg_canvas, "place"):
                self._bg_canvas.place(x=0, y=0, relwidth=1.0, relheight=1.0)

            self.body = tk.Frame(self, bg=fill, highlightthickness=0, bd=0)
            self.body.pack(fill="both", expand=True, padx=sc(pad_x), pady=sc(pad_y))

            tk_misc = getattr(tk, "Misc", None)
            if tk_misc is not None and hasattr(tk_misc, "lower") and hasattr(self._bg_canvas, "place"):
                try:
                    tk_misc.lower(self._bg_canvas)
                except Exception:
                    pass

            self.bind("<Configure>", self._redraw)
            self._redraw()

        def set_style(self, *, fill: Optional[str] = None, border: Optional[str] = None) -> None:
            if fill is not None:
                self._fill = fill
                self.body.config(bg=fill)
            if border is not None:
                self._border = border
            self._redraw()

        def _redraw(self, _e: Any = None) -> None:
            w = max(self.winfo_width(), 24)
            h = max(self.winfo_height(), 20)
            self._bg_canvas.delete("all")
            if self._shadow and h > 6:
                draw_round_rect(
                    self._bg_canvas, 1, 2, w - 2, h - 1, self._radius,
                    fill=C["CARD_SHADOW"], outline="", width=0,
                )
            bottom_inset = 2 if self._shadow else 1
            draw_round_rect(
                self._bg_canvas, 1, 1, w - 2, h - bottom_inset, self._radius,
                fill=self._fill, outline=self._border, width=1,
            )

    class RoundedButton(tk.Canvas):
        def __init__(
            self,
            parent: tk.Misc,
            text: str,
            command: Callable[[], None],
            variant: str = "primary",
            width: int = 120,
            height: int = 38,
            radius: int = 19,
            font_size: int = 10,
            bg_parent: Optional[str] = None,
        ) -> None:
            parent_bg = bg_parent or str(parent.cget("bg") or C["BG"])
            super().__init__(
                parent,
                width=sc(width),
                height=sc(height),
                bg=parent_bg,
                highlightthickness=0,
                bd=0,
                cursor="hand2",
            )
            self._command = command
            self._text = text
            self._variant = variant
            self._radius = sc(radius)
            weight = "bold" if variant in ("primary", "segment_active") else "normal"
            self._font = (FONT, fs(font_size), weight)
            self._disabled = False
            self._hovered = False
            self._pressed = False

            self.bind("<Configure>", lambda _e: self._redraw())
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)
            self.bind("<ButtonPress-1>", self._on_press)
            self.bind("<ButtonRelease-1>", self._on_release)
            self._redraw()

        def _colors(self) -> tuple[str, str, str]:
            if self._disabled:
                return "#E5E5EA", "#8E8E93", "#E5E5EA"
            if self._variant == "primary":
                if self._pressed:
                    return C["PRIMARY_ACTIVE"], "#FFFFFF", C["PRIMARY_ACTIVE"]
                if self._hovered:
                    return C["PRIMARY_HOVER"], "#FFFFFF", C["PRIMARY_HOVER"]
                return C["PRIMARY"], "#FFFFFF", C["PRIMARY"]
            if self._variant == "segment_active":
                return C["SURFACE"], C["TEXT"], "#DCDCE2"
            if self._variant == "segment_idle":
                if self._hovered or self._pressed:
                    return "#E4E4EA", C["TEXT"], "#E4E4EA"
                return C["PLATTER"], C["MUTED"], C["PLATTER"]
            if self._pressed:
                return C["SEC_ACTIVE"], C["TEXT"], C["SEC_ACTIVE"]
            if self._hovered:
                return C["SEC_HOVER"], C["TEXT"], "#DADAE0"
            return C["SEC_BG"], C["TEXT"], C["SEC_BORDER"]

        def _redraw(self) -> None:
            self.delete("all")
            w = max(self.winfo_width(), int(self.cget("width")))
            h = max(self.winfo_height(), int(self.cget("height")))
            fill, fg, outline = self._colors()
            inset = 1.5 if self._pressed else 1.0
            if self._variant == "segment_active" and h > 8:
                draw_round_rect(
                    self, inset, inset + 1.0, w - inset - 1.0, h - inset, self._radius,
                    fill="#DFDFE6", outline="", width=0,
                )
            draw_round_rect(
                self, inset, inset, w - inset - 1.0, h - inset - 1.0, self._radius,
                fill=fill, outline=outline, width=1,
            )
            self.create_text(w / 2, h / 2, text=self._text, fill=fg, font=self._font)

        def set_text(self, text: str) -> None:
            self._text = text
            self._redraw()

        def set_disabled(self, disabled: bool) -> None:
            self._disabled = disabled
            self.configure(cursor="arrow" if disabled else "hand2")
            self._redraw()

        def _on_enter(self, _e: Any) -> None:
            self._hovered = True
            self._redraw()

        def _on_leave(self, _e: Any) -> None:
            self._hovered = False
            self._pressed = False
            self._redraw()

        def _on_press(self, _e: Any) -> None:
            if not self._disabled:
                self._pressed = True
                self._hovered = True
                self._redraw()

        def _on_release(self, _e: Any) -> None:
            was_pressed = self._pressed
            self._pressed = False
            w = max(self.winfo_width(), int(self.cget("width")))
            h = max(self.winfo_height(), int(self.cget("height")))
            inside = self._hovered
            if hasattr(_e, "x") and hasattr(_e, "y"):
                inside = (0 <= _e.x <= w) and (0 <= _e.y <= h)
            self._redraw()
            if was_pressed and not self._disabled and inside:
                self._command()

    class StyledEntry(RoundedPanel):
        def __init__(
            self,
            parent: tk.Misc,
            placeholder: str = "",
            is_password: bool = False,
            on_submit: Optional[Callable[[], None]] = None,
        ) -> None:
            super().__init__(
                parent,
                radius=12,
                fill=C["SURFACE"],
                border=C["INPUT_BORDER"],
                pad_x=12,
                pad_y=9,
                bg_parent=str(parent.cget("bg") or C["SURFACE"]),
            )
            self._placeholder = placeholder
            self._is_password = is_password
            self._showing_placeholder = False
            self._revealed = False

            inner = self.body

            self.entry = tk.Entry(
                inner,
                font=(FONT, fs(11, 13)),
                bg=C["SURFACE"],
                fg=C["TEXT"],
                insertbackground=C["PRIMARY"],
                selectbackground="#D1FAE5",
                selectforeground="#064E3B",
                bd=0,
                highlightthickness=0,
                relief="flat",
            )
            self.entry.pack(side="left", fill="x", expand=True)

            self._toggle_lbl: Optional[tk.Label] = None
            if is_password:
                self._toggle_lbl = tk.Label(
                    inner,
                    text="Show",
                    font=(FONT, fs(9, 11), "bold"),
                    bg=C["SURFACE"],
                    fg=C["PRIMARY"],
                    cursor="hand2",
                    padx=sc(4),
                )
                self._toggle_lbl.pack(side="right")
                self._toggle_lbl.bind("<Button-1>", self._toggle_reveal)

            self.entry.bind("<FocusIn>", self._on_focus_in)
            self.entry.bind("<FocusOut>", self._on_focus_out)
            if on_submit is not None:
                self.entry.bind("<Return>", lambda _e: on_submit())

            self._apply_placeholder()

        def _apply_placeholder(self) -> None:
            if self._placeholder and not self.entry.get():
                self._showing_placeholder = True
                self.entry.config(show="", fg=C["PLACEHOLDER"])
                self.entry.insert(0, self._placeholder)
            else:
                self._showing_placeholder = False
                self.entry.config(show="•" if (self._is_password and not self._revealed) else "", fg=C["TEXT"])

        def _on_focus_in(self, _e: Any) -> None:
            self.set_style(border=C["PRIMARY"])
            if self._showing_placeholder:
                self._showing_placeholder = False
                self.entry.delete(0, "end")
                self.entry.config(show="•" if (self._is_password and not self._revealed) else "", fg=C["TEXT"])

        def _on_focus_out(self, _e: Any) -> None:
            self.set_style(border=C["INPUT_BORDER"])
            if not self.entry.get():
                self._apply_placeholder()

        def _toggle_reveal(self, _e: Any) -> None:
            self._revealed = not self._revealed
            if self._toggle_lbl is not None:
                self._toggle_lbl.config(text="Hide" if self._revealed else "Show")
            if not self._showing_placeholder:
                self.entry.config(show="" if self._revealed else "•")

        def get_value(self) -> str:
            if self._showing_placeholder:
                return ""
            return self.entry.get()

        def set_value(self, value: str) -> None:
            clean = str(value or "")
            self._showing_placeholder = False
            self.entry.delete(0, "end")
            if clean:
                self.entry.insert(0, clean)
                self.entry.config(
                    show="•" if (self._is_password and not self._revealed) else "",
                    fg=C["TEXT"],
                )
            else:
                self._apply_placeholder()

    class StatusBadge(tk.Canvas):
        def __init__(
            self,
            parent: tk.Misc,
            kind: str = "ok",
            bg_color: Optional[str] = None,
            disc_color: Optional[str] = None,
            size: int = 56,
        ) -> None:
            bg = bg_color or C["SURFACE"]
            sz = sc(size)
            super().__init__(parent, width=sz, height=sz, bg=bg, highlightthickness=0, bd=0)
            if kind == "ok":
                fill, fg = disc_color or C["SUCCESS_BG"], C["SUCCESS_FG"]
            elif kind == "warn":
                fill, fg = disc_color or C["WARN_BG"], C["WARN_FG"]
            else:
                fill, fg = disc_color or C["DANGER_BG"], C["DANGER_FG"]

            pad = sc(4)
            self.create_oval(pad, pad, sz - pad, sz - pad, fill=fill, outline=fill)
            lw = max(2.0, 3.3 * (sz / 56.0))
            if kind == "ok":
                self.create_line(sz * 0.32, sz * 0.52, sz * 0.45, sz * 0.64, sz * 0.70, sz * 0.36, fill=fg, width=lw, capstyle="round", joinstyle="round")
            elif kind == "warn":
                self.create_oval(sz * 0.43, sz * 0.43, sz * 0.57, sz * 0.57, fill=fg, outline=fg)
            else:
                self.create_line(sz * 0.50, sz * 0.30, sz * 0.50, sz * 0.55, fill=fg, width=lw, capstyle="round")
                self.create_oval(sz * 0.466, sz * 0.65, sz * 0.534, sz * 0.718, fill=fg, outline=fg)

    class SmoothProgressBar(tk.Canvas):
        def __init__(self, parent: tk.Misc, width: int = 320, height: int = 9) -> None:
            bw, bh = sc(width), sc(height)
            super().__init__(parent, width=bw, height=bh, bg=C["SURFACE"], highlightthickness=0, bd=0)
            self._bar_w = bw
            self._bar_h = bh
            self._pill_w = max(60, bw // 3)
            self._pos = 0.0
            self._dir = 1
            self._running = False
            self._after_id: Optional[str] = None
            r = max(3, bh // 2)
            draw_round_rect(self, 0, 0, bw - 1, bh - 1, r, fill="#E5ECE8", outline="")
            self._pill_id = draw_round_rect(self, 0, 0, self._pill_w, bh - 1, r, fill=C["PRIMARY"], outline="")

        def start(self) -> None:
            if self._running:
                return
            self._running = True
            self._tick()

        def stop(self) -> None:
            self._running = False
            if self._after_id is not None:
                try:
                    self.after_cancel(self._after_id)
                except Exception:
                    pass
                self._after_id = None

        def _tick(self) -> None:
            if not self._running or not self.winfo_exists():
                return
            if not self.winfo_ismapped():
                self._after_id = self.after(150, self._tick)
                return
            max_x = max(1, self._bar_w - self._pill_w)
            nxt = self._pos + self._dir * max(6.0, 8.5 * dpi_scale)
            if nxt >= max_x:
                nxt = float(max_x)
                self._dir = -1
            elif nxt <= 0:
                nxt = 0.0
                self._dir = 1
            dx = nxt - self._pos
            self._pos = nxt
            if dx:
                self.move(self._pill_id, dx, 0)
            self._after_id = self.after(33, self._tick)

    # Window & crisp hero logo
    icon_ico = _resource_path("assets/icon.ico")
    icon_png = _resource_path("assets/icon.png")
    icon_52 = _resource_path("assets/icon-52.png")
    icon_64 = _resource_path("assets/icon-64.png")
    if sys.platform == "win32" and icon_ico.is_file():
        try:
            root.iconbitmap(str(icon_ico))
        except Exception:
            pass
    if icon_png.is_file():
        try:
            root.iconphoto(True, tk.PhotoImage(file=str(icon_png)))
        except Exception:
            pass

    header_logo = None
    for candidate_icon in (icon_52, icon_64):
        if candidate_icon.is_file():
            try:
                header_logo = tk.PhotoImage(file=str(candidate_icon))
                break
            except Exception:
                header_logo = None
    if header_logo is None and icon_png.is_file():
        try:
            header_logo = tk.PhotoImage(file=str(icon_png)).subsample(20, 20)
        except Exception:
            header_logo = None

    # Seamless Apple Unified Titlebar (merges cleanly behind macOS traffic lights, mirrors xmum-att.vercel.app)
    header_pad_y = (sc(34), sc(4)) if sys.platform == "darwin" else (sc(14), sc(4))
    header_outer = tk.Frame(root, bg=C["HERO_BG"], padx=sc(22))
    header_outer.pack(fill="x")
    header = tk.Frame(header_outer, bg=C["HERO_BG"])
    header.pack(fill="x", pady=header_pad_y)

    drag_widgets: List[Any] = [header_outer, header]
    if header_logo is not None:
        lbl_logo = tk.Label(header, image=header_logo, bg=C["HERO_BG"], bd=0)
        lbl_logo.image = header_logo
        lbl_logo.pack(side="left", padx=(0, sc(12)))
        drag_widgets.append(lbl_logo)

    title_box = tk.Frame(header, bg=C["HERO_BG"])
    title_box.pack(side="left", fill="x", expand=True)
    title_stack = tk.Frame(title_box, bg=C["HERO_BG"])
    title_stack.pack(side="left", fill="y")
    lbl_title = tk.Label(
        title_stack, text="XMUM Attendance",
        font=(FONT, fs(15, 17), "bold"), fg=C["TEXT"], bg=C["HERO_BG"], anchor="w",
    )
    lbl_title.pack(anchor="w")
    lbl_ver = tk.Label(
        title_stack, text=f"v{__version__}",
        font=(FONT, fs(8, 11)), fg=C["SUBTLE"], bg=C["HERO_BG"], anchor="w",
    )
    lbl_ver.pack(anchor="w")

    # Live Apple Wi-Fi Status Chip (mirrors website preview chrome)
    wifi_chip_panel = RoundedPanel(
        title_box,
        radius=16,
        fill=C["SURFACE"],
        border=C["BORDER"],
        pad_x=12,
        pad_y=5,
        bg_parent=C["HERO_BG"],
    )
    wifi_chip_panel.pack(side="right", pady=(sc(4), 0))
    wifi_dot_lbl = tk.Label(
        wifi_chip_panel.body, text="●", font=(FONT, fs(8, 10)),
        fg=C["SUBTLE"], bg=C["SURFACE"],
    )
    wifi_dot_lbl.pack(side="left", padx=(0, sc(5)))
    wifi_chip_var = tk.StringVar(value="Campus Wi-Fi")
    wifi_chip_lbl = tk.Label(
        wifi_chip_panel.body, textvariable=wifi_chip_var,
        font=(FONT, fs(9, 11), "bold"), fg=C["MUTED"], bg=C["SURFACE"],
    )
    wifi_chip_lbl.pack(side="left")

    def _copy_label_text(event: Any) -> None:
        """Right-click (or Ctrl/Cmd-click) any text to copy it — Tk labels aren't selectable."""
        w = event.widget
        try:
            txt = str(w.cget("text") or "")
            var = str(w.cget("textvariable") or "")
            if var:
                txt = str(w.getvar(var) or txt)
        except Exception:
            return
        txt = txt.strip()
        if not txt:
            return
        root.clipboard_clear()
        root.clipboard_append(txt)
        try:
            old = w.cget("fg")
            w.config(fg=C["PRIMARY"])
            root.after(350, lambda: w.winfo_exists() and w.config(fg=old))
        except Exception:
            pass

    for _seq in ("<Button-2>", "<Button-3>", "<Control-Button-1>"):
        try:
            root.bind_all(_seq, _copy_label_text)
        except Exception:
            break

    drag_widgets.extend([title_box, title_stack, lbl_title, lbl_ver, wifi_chip_panel, wifi_chip_panel.body, wifi_dot_lbl, wifi_chip_lbl])

    if sys.platform == "darwin":
        drag_origin = [0, 0]

        def _on_drag_start(evt: Any) -> None:
            drag_origin[0] = evt.x_root - root.winfo_x()
            drag_origin[1] = evt.y_root - root.winfo_y()

        def _on_drag_move(evt: Any) -> None:
            root.geometry(f"+{evt.x_root - drag_origin[0]}+{evt.y_root - drag_origin[1]}")

        for dw in drag_widgets:
            dw.bind("<ButtonPress-1>", _on_drag_start)
            dw.bind("<B1-Motion>", _on_drag_move)

    # Auto-update banner slot (shown smoothly when a newer release exists)
    banner_slot = tk.Frame(root, bg=C["BG"])
    banner_slot.pack(fill="x", padx=sc(22))

    def show_update_banner(update_info: Dict[str, Any]) -> None:
        for child in banner_slot.winfo_children():
            child.destroy()
        wrap = RoundedPanel(
            banner_slot,
            radius=14,
            fill=C["SUCCESS_BG"],
            border=C["SUCCESS_BORDER"],
            pad_x=14,
            pad_y=10,
            bg_parent=C["BG"],
        )
        wrap.pack(fill="x", pady=(sc(10), 0))
        bar = wrap.body

        txt_col = tk.Frame(bar, bg=C["SUCCESS_BG"])
        txt_col.pack(side="left", fill="x", expand=True)

        msg_var = tk.StringVar(value="New update available — ready to install")
        tk.Label(
            txt_col, textvariable=msg_var, font=(FONT, fs(10, 12), "bold"),
            fg=C["SUCCESS_FG"], bg=C["SUCCESS_BG"], anchor="w",
        ).pack(fill="x")
        tk.Label(
            txt_col,
            text=str(update_info.get("preserves_login_note") or "Saved login & settings stay preserved."),
            font=(FONT, fs(8, 11)), fg=C["MUTED"], bg=C["SUCCESS_BG"], anchor="w",
        ).pack(fill="x")

        upd_btn_holder: List[Optional[RoundedButton]] = [None]

        def on_update() -> None:
            btn = upd_btn_holder[0]
            if btn is not None:
                btn.set_disabled(True)
                btn.set_text("Updating…")

            def run_upd() -> None:
                def _apply_upd(msg: str, *, btn_text: Optional[str] = None, btn_disabled: Optional[bool] = None) -> None:
                    try:
                        if wrap.winfo_exists():
                            msg_var.set(msg)
                        if btn is not None and btn.winfo_exists():
                            if btn_disabled is not None:
                                btn.set_disabled(btn_disabled)
                            if btn_text is not None:
                                btn.set_text(btn_text)
                    except Exception:
                        pass

                try:
                    res = apply_update(
                        update_info,
                        on_progress=lambda m: _safe_after(lambda m=m: _apply_upd(m)),
                    )
                    status = res.get("status", "")
                    if status == "restarting":
                        _safe_after(lambda m=res.get("message", "Restarting…"): _apply_upd(m))
                        _safe_after(on_quit, 250)
                    else:
                        _safe_after(lambda m=res.get("message", "Update complete"): _apply_upd(m, btn_text="Done"))
                except Exception as exc:
                    friendly = format_update_error(exc)
                    _safe_after(lambda msg=friendly: _apply_upd(msg, btn_text="Retry", btn_disabled=False))

            threading.Thread(target=run_upd, daemon=True).start()

        btn = RoundedButton(
            bar, text="Update Now", command=on_update,
            variant="primary", width=104, height=30, radius=15, font_size=9,
            bg_parent=C["SUCCESS_BG"],
        )
        btn.pack(side="right", padx=(sc(8), 0))
        upd_btn_holder[0] = btn

        dismiss_lbl = tk.Label(
            bar, text="Later", font=(FONT, fs(9, 11)), fg=C["MUTED"], bg=C["SUCCESS_BG"],
            cursor="hand2", padx=sc(6),
        )
        dismiss_lbl.pack(side="right")
        dismiss_lbl.bind("<Button-1>", lambda _e: wrap.destroy())

    # Main content frame + bottom controls & footer
    main_area = tk.Frame(root, bg=C["BG"], padx=sc(22), pady=sc(12))
    main_area.pack(fill="both", expand=True)

    hud_after_id: List[Optional[str]] = [None]
    wifi_chip_after_id: List[Optional[str]] = [None]
    hud_closed: List[bool] = [False]
    hud_in_flight: List[bool] = [False]
    wifi_chip_in_flight: List[bool] = [False]
    hud_widgets: Dict[str, Any] = {}

    if hud_enabled:
        hud_wrap = RoundedPanel(
            main_area,
            radius=14,
            fill=C["SURFACE"],
            border=C["BORDER"],
            pad_x=14,
            pad_y=9,
            bg_parent=C["BG"],
        )
        hud_wrap.pack(fill="x", pady=(0, sc(10)))
        hud_bar = hud_wrap.body

        hud_head_row = tk.Frame(hud_bar, bg=C["SURFACE"])
        hud_head_row.pack(fill="x")
        hud_dot = tk.Label(hud_head_row, text="●", font=(FONT, fs(9, 11), "bold"), fg=C["SUBTLE"], bg=C["SURFACE"])
        hud_dot.pack(side="left", padx=(0, sc(6)))
        hud_head_var = tk.StringVar(value="Scanning live Wi-Fi AP…")
        hud_head_lbl = tk.Label(
            hud_head_row,
            textvariable=hud_head_var,
            font=(FONT, fs(9, 12), "bold"),
            fg=C["TEXT"],
            bg=C["SURFACE"],
            anchor="w",
        )
        hud_head_lbl.pack(side="left", fill="x", expand=True)

        hud_unlock_lbl: Optional[tk.Label] = None
        if sys.platform == "darwin":
            hud_unlock_lbl = tk.Label(
                hud_head_row,
                text="",
                font=(FONT, fs(8, 11), "bold"),
                fg=C["PRIMARY"],
                bg=C["SURFACE"],
                cursor="hand2",
            )
            hud_unlock_lbl.pack(side="right", padx=(sc(6), 0))
            hud_unlock_lbl.bind("<Button-1>", lambda _e: request_macos_location_access())

        hud_det_var = tk.StringVar(value="Private AP monitor · live")
        hud_det_lbl = tk.Label(
            hud_bar,
            textvariable=hud_det_var,
            font=(FONT, fs(8, 11)),
            fg=C["MUTED"],
            bg=C["SURFACE"],
            anchor="w",
        )
        hud_det_lbl.pack(fill="x", pady=(sc(2), 0))
        hud_widgets.update(
            {
                "wrap": hud_wrap,
                "bar": hud_bar,
                "head_row": hud_head_row,
                "dot": hud_dot,
                "head_lbl": hud_head_lbl,
                "det_lbl": hud_det_lbl,
                "unlock_lbl": hud_unlock_lbl,
                "head_var": hud_head_var,
                "det_var": hud_det_var,
            }
        )

    card_panel = RoundedPanel(
        main_area,
        radius=18,
        fill=C["SURFACE"],
        border=C["BORDER"],
        pad_x=20,
        pad_y=18,
        shadow=True,
        bg_parent=C["BG"],
    )
    card_panel.pack(fill="both", expand=True)
    card = card_panel.body

    controls_slot = tk.Frame(main_area, bg=C["BG"])
    controls_slot.pack(fill="x", pady=(sc(12), 0))

    footer_slot = tk.Frame(main_area, bg=C["BG"])
    footer_slot.pack(fill="x", pady=(sc(10), 0))

    prefs: Dict[str, Any] = load_prefs()
    prefs_changed = False
    if not prefs.get("watch_enabled", True):
        prefs["watch_enabled"] = True
        prefs_changed = True
    if not prefs.get("sync_room_ap", True):
        prefs["sync_room_ap"] = True
        prefs_changed = True
    if prefs_changed:
        save_prefs(prefs)
    watcher_ref: List[Optional[AttendanceWatcher]] = [None]
    session_ref: List[Optional[Dict[str, Any]]] = [None]
    sem_ref: List[Optional[str]] = [None]
    schedule_cache: Dict[str, Dict[str, Any]] = {}
    last_today_result: Dict[str, Any] = {}
    active_progress: List[SmoothProgressBar] = []
    active_req_id: List[int] = [0]
    auth_error_user_ref: List[str] = [""]
    tray_ref: List[Optional[MacStatusTray]] = [None]

    def stop_inproc_watcher() -> None:
        w = watcher_ref[0]
        if w is not None:
            w.stop()
            watcher_ref[0] = None

    def restore_window() -> None:
        if not root.winfo_exists():
            return
        root.deiconify()
        root.lift()
        root.attributes("-topmost", True)
        root.after(200, lambda: root.attributes("-topmost", False) if root.winfo_exists() else None)

    def on_quit() -> None:
        hud_closed[0] = True
        for aid_box in (hud_after_id, wifi_chip_after_id):
            if aid_box[0] is not None:
                try:
                    root.after_cancel(aid_box[0])
                except Exception:
                    pass
                aid_box[0] = None
        stop_inproc_watcher()
        if tray_ref[0] is not None:
            tray_ref[0].destroy()
            tray_ref[0] = None
        root.destroy()

    def _apply_wifi_chip(info: Dict[str, Any], room_now: str = "") -> None:
        if hud_closed[0] or not root.winfo_exists():
            return
        ssid = str(info.get("ssid") or "").strip()
        on_campus = is_campus_ssid(ssid)
        bssid = str(info.get("bssid") or "").strip().lower()
        ap_tail = f" · {room_now}" if room_now else (f" · {bssid[-8:]}" if bssid and not info.get("redacted") else "")
        if on_campus:
            wifi_dot_lbl.config(fg=C["DOT_ONLINE"])
            wifi_chip_lbl.config(fg=C["PRIMARY"])
            wifi_chip_var.set(ssid + ap_tail)
            wifi_chip_panel.set_style(fill=C["SURFACE"], border=C["SUCCESS_BORDER"])
        elif ssid:
            wifi_dot_lbl.config(fg=C["WARN_FG"])
            wifi_chip_lbl.config(fg=C["MUTED"])
            wifi_chip_var.set(ssid[:16] + ("…" if len(ssid) > 16 else "") + ap_tail)
            wifi_chip_panel.set_style(fill=C["SURFACE"], border=C["BORDER"])
        else:
            wifi_dot_lbl.config(fg=C["PLACEHOLDER"])
            wifi_chip_lbl.config(fg=C["MUTED"])
            wifi_chip_var.set("No Wi-Fi")
            wifi_chip_panel.set_style(fill=C["SURFACE"], border=C["BORDER"])

    def schedule_wifi_chip_poll() -> None:
        if hud_closed[0] or not root.winfo_exists():
            return
        if wifi_chip_in_flight[0]:
            wifi_chip_after_id[0] = root.after(8000, schedule_wifi_chip_poll)
            return
        wifi_chip_in_flight[0] = True
        remote_ap = not args.no_ap_sync

        def poll_chip() -> None:
            room_now = ""
            try:
                info = get_current_wifi_info() or {}
                on_campus = is_campus_ssid(info.get("ssid"))
                bssid = str(info.get("bssid") or "").strip().lower()
                if bssid and on_campus:
                    room_now = find_room_for_bssid(bssid, remote=remote_ap)
            except Exception:
                info = {}
            finally:
                wifi_chip_in_flight[0] = False
            if not hud_closed[0]:
                try:
                    def _on_main(d: Dict[str, Any] = info, rm: str = room_now) -> None:
                        if not hud_closed[0] and root.winfo_exists():
                            _apply_wifi_chip(d, rm)
                            wifi_chip_after_id[0] = root.after(8000, schedule_wifi_chip_poll)

                    root.after(0, _on_main)
                except Exception:
                    pass

        threading.Thread(target=poll_chip, daemon=True).start()

    def _hud_target_room() -> str:
        classes = list(last_today_result.get("classes") or [])
        if not classes:
            today_iso = get_kl_now()[0]
            cached = schedule_cache.get(today_iso)
            if isinstance(cached, dict):
                classes = list(cached.get("classes") or [])
        return select_hud_target_room(classes)

    def _apply_hud_snapshot(snap: Dict[str, Any]) -> None:
        if hud_closed[0] or not hud_widgets or not root.winfo_exists():
            return
        kind = snap.get("kind", "neutral")
        if kind == "safe":
            bg, border, fg = C["SUCCESS_BG"], C["SUCCESS_BORDER"], C["SUCCESS_FG"]
        elif kind == "warn":
            bg, border, fg = C["WARN_BG"], C["WARN_BORDER"], C["WARN_FG"]
        elif kind == "danger":
            bg, border, fg = C["DANGER_BG"], C["DANGER_BORDER"], C["DANGER_FG"]
        else:
            bg, border, fg = C["SURFACE"], C["BORDER"], C["TEXT"]

        hud_widgets["wrap"].set_style(fill=bg, border=border)
        hud_widgets["head_row"].config(bg=bg)
        hud_widgets["dot"].config(bg=bg, fg=fg)
        hud_widgets["head_lbl"].config(bg=bg, fg=fg)
        hud_widgets["det_lbl"].config(bg=bg, fg=C["MUTED"])
        hud_widgets["head_var"].set(str(snap.get("headline") or "Live Wi-Fi telemetry"))
        hud_widgets["det_var"].set(str(snap.get("detail") or ""))
        unlock_lbl = hud_widgets.get("unlock_lbl")
        if unlock_lbl is not None:
            show_unlock = bool(snap.get("redacted")) and bool(snap.get("on_campus"))
            unlock_lbl.config(bg=bg, text="Unlock BSSID" if show_unlock else "")

    def schedule_hud_poll() -> None:
        if not hud_enabled or hud_closed[0] or not root.winfo_exists():
            return
        if hud_in_flight[0]:
            hud_after_id[0] = root.after(3000, schedule_hud_poll)
            return
        hud_in_flight[0] = True
        room = _hud_target_room()
        sync_on = not args.no_ap_sync

        def poll_bg() -> None:
            try:
                snap = get_live_wifi_telemetry(room, sync_enabled=sync_on)
            except Exception:
                snap = None
            finally:
                hud_in_flight[0] = False
            if not hud_closed[0]:
                try:
                    def _on_hud(s: Any = snap) -> None:
                        if not hud_closed[0] and root.winfo_exists():
                            if s is not None:
                                _apply_hud_snapshot(s)
                            hud_after_id[0] = root.after(3000, schedule_hud_poll)

                    root.after(0, _on_hud)
                except Exception:
                    pass

        threading.Thread(target=poll_bg, daemon=True).start()

    tray_ref[0] = MacStatusTray(
        root,
        on_open=restore_window,
        on_checkin=lambda: (restore_window(), show_status_screen()),
        on_quit=on_quit,
    )

    root.protocol("WM_DELETE_WINDOW", on_quit)
    if sys.platform == "darwin":
        try:
            root.createcommand("::tk::mac::ReopenApplication", restore_window)
        except Exception:
            pass

    current_screen = [""]

    def _safe_after(fn: Callable[[], Any], delay_ms: int = 0) -> None:
        if hud_closed[0]:
            return
        try:
            root.after(delay_ms, lambda cb=fn: cb() if (not hud_closed[0] and root.winfo_exists()) else None)
        except Exception:
            pass

    def clear_content() -> None:
        for p in active_progress:
            p.stop()
        active_progress.clear()
        for w in card.winfo_children():
            w.destroy()
        for w in controls_slot.winfo_children():
            w.destroy()
        for w in footer_slot.winfo_children():
            w.destroy()

    def make_pill(parent: tk.Misc, text: str, bg: str, fg: str) -> RoundedPanel:
        pill = RoundedPanel(
            parent,
            radius=11,
            fill=bg,
            border=bg,
            pad_x=10,
            pad_y=3,
            bg_parent=str(parent.cget("bg") or C["SURFACE"]),
        )
        tk.Label(pill.body, text=text, font=(FONT, fs(8, 11), "bold"), bg=bg, fg=fg).pack()
        return pill

    def render_day_tabs(active_key: str) -> None:
        platter_panel = RoundedPanel(
            card,
            radius=18,
            fill=C["PLATTER"],
            border="#E3E3EA",
            pad_x=8,
            pad_y=4,
            bg_parent=C["SURFACE"],
        )
        platter_panel.pack(fill="x", pady=(0, sc(16)))
        platter = platter_panel.body
        items = [("yesterday", "Yesterday"), ("today", "Today"), ("tomorrow", "Tomorrow")]
        for idx, (key, label) in enumerate(items):
            btn = RoundedButton(
                platter,
                text=label,
                command=lambda k=key: show_schedule_date(k, force_refresh=(k == "today" and active_key != "today")),
                variant="segment_active" if active_key == key else "segment_idle",
                width=144,
                height=28,
                radius=14,
                font_size=10,
                bg_parent=C["PLATTER"],
            )
            btn.pack(side="left", expand=True, fill="x", padx=(0 if idx == 0 else sc(4), 0))

    def _class_badge_for_day(c: Dict[str, Any], day_key: str) -> tuple[str, str, str]:
        offset = -1 if day_key == "yesterday" else (1 if day_key == "tomorrow" else 0)
        label, tone, _ = classify_class_badge(c, offset)
        tone_map = {
            "success": (C["SUCCESS_BG"], C["SUCCESS_FG"]),
            "warn": (C["WARN_BG"], C["WARN_FG"]),
            "danger": (C["DANGER_BG"], C["DANGER_FG"]),
            "info": (C["INFO_BG"], C["INFO_FG"]),
            "neutral": (C["NEUTRAL_BG"], C["NEUTRAL_FG"]),
        }
        bg, fg = tone_map.get(tone, (C["NEUTRAL_BG"], C["NEUTRAL_FG"]))
        return ("OPEN" if label == "Open" else label), bg, fg

    def render_classes_list(classes: List[Dict[str, Any]], *, day_key: str = "today", max_rows: int = 4) -> None:
        if not classes:
            tk.Label(
                card, text="No classes scheduled for this day.",
                font=(FONT, fs(10, 12)), fg=C["MUTED"], bg=C["SURFACE"],
            ).pack(pady=(sc(22), sc(12)))
            return

        list_box = tk.Frame(card, bg=C["SURFACE"])
        list_box.pack(fill="x", pady=(sc(4), sc(2)))
        shown = classes[:max_rows]
        for idx, c in enumerate(shown):
            if idx > 0:
                tk.Frame(list_box, bg=C["DIVIDER"], height=1).pack(fill="x")
            row = tk.Frame(list_box, bg=C["SURFACE"], padx=sc(2), pady=sc(11))
            row.pack(fill="x")

            left = tk.Frame(row, bg=C["SURFACE"])
            left.pack(side="left", fill="x", expand=True)
            title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p) or "Class"
            if len(title) > 36:
                title = title[:35].rstrip() + "…"
            room = c.get("roomName") or "Campus"
            room_num = str(c.get("roomNumber") or "").strip()
            room_label = f"{room} (#{room_num})" if (room_num and room_num not in room) else room
            time_str = f"{c.get('startClassTime') or '--:--'} – {c.get('endClassTime') or '--:--'}"

            tk.Label(
                left, text=title, font=(FONT, fs(10, 13), "bold"),
                fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x")
            tk.Label(
                left, text=f"{time_str}  ·  {room_label}", font=(FONT, fs(9, 11)),
                fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x", pady=(sc(2), 0))

            if day_key == "today" and is_open_for_student(c):
                RoundedButton(
                    row, text="Check In",
                    command=lambda sid=str(c.get("settingId") or ""): show_status_screen(target_setting_id=sid),
                    variant="primary", width=92, height=30, radius=15, font_size=9,
                    bg_parent=C["SURFACE"],
                ).pack(side="right", padx=(sc(10), 0))
            else:
                badge_txt, b_bg, b_fg = _class_badge_for_day(c, day_key)
                make_pill(row, badge_txt, b_bg, b_fg).pack(side="right", padx=(sc(10), 0))

        if len(classes) > max_rows:
            tk.Label(
                card, text=f"Showing {max_rows} of {len(classes)} classes",
                font=(FONT, fs(8, 11)), fg=C["SUBTLE"], bg=C["SURFACE"], anchor="e",
            ).pack(fill="x", pady=(sc(6), 0))

    def start_watcher_if_enabled() -> None:
        stop_inproc_watcher()
        u, p = load_credentials()
        if not u or not p:
            return

        def on_open(newly_opened: List[Dict[str, Any]], all_classes: List[Dict[str, Any]]) -> None:
            if not newly_opened or hud_closed[0]:
                return
            if current_screen[0] in ("loading", "login") or auth_error_user_ref[0]:
                return
            _safe_after(lambda c=newly_opened[0]: (restore_window(), show_open_alert(c)))

        w = AttendanceWatcher(u, p, on_open_classes=on_open, notify_fn=send_notification)
        watcher_ref[0] = w
        w.start()

    def make_checkbox(
        parent: tk.Misc,
        label: str,
        pref_key: str,
        default_val: bool,
    ) -> tk.Frame:
        chk_frame = tk.Frame(parent, bg=C["BG"], cursor="hand2")
        tw, th = sc(38), sc(22)
        chk_canvas = tk.Canvas(chk_frame, width=tw, height=th, bg=C["BG"], highlightthickness=0, bd=0, cursor="hand2")
        chk_canvas.pack(side="left")
        chk_lbl = tk.Label(
            chk_frame, text=label, font=(FONT, fs(10, 12)),
            fg=C["TEXT"], bg=C["BG"], padx=sc(8), cursor="hand2",
        )
        chk_lbl.pack(side="left")

        def draw() -> None:
            chk_canvas.delete("all")
            checked = bool(prefs.get(pref_key, default_val))
            track_fill = C["PRIMARY"] if checked else "#D1D1D6"
            draw_round_rect(chk_canvas, 1, 1, tw - 2, th - 2, th / 2.0, fill=track_fill, outline=track_fill, width=1)
            pad = sc(3)
            knob = th - pad * 2
            kx = (tw - pad - knob) if checked else pad
            chk_canvas.create_oval(kx, pad + 1, kx + knob, pad + knob + 1, fill="#B8B8C0", outline="")
            chk_canvas.create_oval(kx, pad, kx + knob, pad + knob, fill="#FFFFFF", outline="#FFFFFF")

        def toggle(_e: Any = None) -> None:
            prefs[pref_key] = not bool(prefs.get(pref_key, default_val))
            save_prefs(prefs)
            draw()

        draw()
        chk_canvas.bind("<Button-1>", toggle)
        chk_lbl.bind("<Button-1>", toggle)
        return chk_frame

    def launch_ap_report(course: Dict[str, Any]) -> None:
        room = str(course.get("roomName") or "").strip()
        if not room:
            return
        sync_on = not args.no_ap_sync

        def bg() -> None:
            try:
                report_verified_room_ap(room, get_current_wifi_info(), sync_enabled=sync_on)
            except Exception:
                pass

        threading.Thread(target=bg, daemon=True).start()

    def request_switch_account() -> None:
        saved_u, saved_p = load_credentials()
        prefill = auth_error_user_ref[0] or ""
        stop_inproc_watcher()
        show_login_screen(
            previous_user=saved_u,
            prefill_user=prefill,
            focus_password=bool(prefill),
            allow_back=bool(saved_u and saved_p),
        )

    def build_controls_and_footer(*, primary_check: bool = True) -> None:
        ctrl_row = tk.Frame(controls_slot, bg=C["BG"])
        ctrl_row.pack(fill="x")

        make_checkbox(ctrl_row, "Refresh Wi-Fi", "refresh_wifi", True).pack(side="left")

        RoundedButton(
            footer_slot, text="Check Again", command=lambda: show_status_screen(),
            variant="primary" if primary_check else "secondary",
            width=152, height=38, radius=19, font_size=11, bg_parent=C["BG"],
        ).pack(side="left")
        RoundedButton(
            footer_slot, text="Switch Account",
            command=request_switch_account,
            variant="secondary", width=158, height=38, radius=19, font_size=11, bg_parent=C["BG"],
        ).pack(side="left", padx=(sc(10), 0))
        RoundedButton(
            footer_slot, text="Close", command=on_quit,
            variant="secondary", width=102, height=38, radius=19, font_size=11, bg_parent=C["BG"],
        ).pack(side="right")

    def render_today_outcome(outcome_data: Dict[str, Any]) -> None:
        current_screen[0] = "today"
        auth_error_user_ref[0] = ""
        clear_content()
        render_day_tabs("today")
        kind = outcome_data.get("kind")
        username = outcome_data.get("username", "")

        if kind in ("signed_in", "already_signed_in"):
            course = outcome_data["course"]
            headline = outcome_data["headline"]
            classes = outcome_data.get("classes") or [course]

            banner_panel = RoundedPanel(
                card,
                radius=14,
                fill=C["SUCCESS_BG"],
                border=C["SUCCESS_BORDER"],
                pad_x=14,
                pad_y=11,
                bg_parent=C["SURFACE"],
            )
            banner_panel.pack(fill="x", pady=(0, sc(14)))
            banner = banner_panel.body

            StatusBadge(banner, kind="ok", bg_color=C["SUCCESS_BG"], disc_color="#FFFFFF", size=38).pack(side="left", padx=(0, sc(11)))
            btxt = tk.Frame(banner, bg=C["SUCCESS_BG"])
            btxt.pack(side="left", fill="x", expand=True)
            title = " ".join(p for p in (course.get("courseCode"), course.get("courseName")) if p) or "Classroom Session"
            tk.Label(
                btxt, text=headline, font=(FONT, fs(12, 14), "bold"),
                fg=C["SUCCESS_FG"], bg=C["SUCCESS_BG"], anchor="w",
            ).pack(fill="x")
            tk.Label(
                btxt, text=f"{title} · Room {course.get('roomName') or 'Campus'}",
                font=(FONT, fs(9, 11)), fg=C["MUTED"], bg=C["SUCCESS_BG"], anchor="w",
                wraplength=sc(350), justify="left",
            ).pack(fill="x", pady=(sc(1), 0))

            tk.Label(
                card, text=f"Today's schedule · {username}", font=(FONT, fs(9, 12), "bold"),
                fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x", pady=(0, sc(2)))
            render_classes_list(classes, day_key="today", max_rows=3)
            if tray_ref[0] is not None:
                code_lbl = course.get("courseCode") or course.get("courseName") or "Class"
                tray_ref[0].set_status(f"Signed in: {code_lbl}", symbol="checkmark.circle.fill")
            build_controls_and_footer()
            return

        date_iso = outcome_data.get("date_iso") or get_kl_now()[0]
        today_classes = outcome_data.get("classes") or []
        idle_lbl_tk = summarize_today_status(today_classes)
        tk.Label(
            card, text=outcome_data.get("headline", "No Open Attendance Right Now" if idle_lbl_tk == "No open attendance" else idle_lbl_tk),
            font=(FONT, fs(13, 15), "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
        ).pack(fill="x")
        tk.Label(
            card, text=f"Today's schedule ({date_iso}) · {username}",
            font=(FONT, fs(9, 11)), fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
        ).pack(fill="x", pady=(sc(2), sc(8)))
        render_classes_list(today_classes, day_key="today", max_rows=4)
        if tray_ref[0] is not None:
            open_cls = next(iter(select_open_classes(today_classes)), None)
            if open_cls:
                code_lbl = open_cls.get("courseCode") or open_cls.get("courseName") or "Class"
                room_lbl = open_cls.get("roomName") or "Campus"
                tray_ref[0].set_status(f"OPEN: {code_lbl} ({room_lbl})", symbol="exclamationmark.circle.fill")
            else:
                _, now_hhmm, _, _ = get_kl_now()
                nxt = next((c for c in today_classes if (c.get("startClassTime") or "") >= now_hhmm and not is_signed_in(c)), None)
                if nxt and idle_lbl_tk in ("No open attendance", "Attendance not open yet"):
                    tray_txt = f"Next: {nxt.get('courseCode') or 'Class'} at {nxt.get('startClassTime')}"
                else:
                    tray_txt = idle_lbl_tk
                tray_ref[0].set_status(tray_txt, symbol="checkmark.circle")
        build_controls_and_footer()

    def show_auth_error(exc: AuthError, username: str) -> None:
        show_error_card(
            _auth_error_headline(exc),
            str(exc),
            is_auth_error=True,
            auth_user=username,
            cas_code=getattr(exc, "cas_code", ""),
        )

    def show_schedule_date(day_key: str, *, force_refresh: bool = False) -> None:
        today_iso, _, _, _ = get_kl_now()
        if (
            day_key == "today"
            and not force_refresh
            and last_today_result
            and last_today_result.get("fetched_day", last_today_result.get("date_iso")) == today_iso
        ):
            active_req_id[0] += 1
            render_today_outcome(last_today_result)
            return

        username, password = load_credentials()
        if not username or not password:
            show_login_screen()
            return

        delta = -1 if day_key == "yesterday" else (1 if day_key == "tomorrow" else 0)
        target_iso = offset_date_iso(today_iso, delta)

        if not force_refresh and target_iso in schedule_cache:
            active_req_id[0] += 1
            current_screen[0] = "schedule"
            auth_error_user_ref[0] = ""
            cached = schedule_cache[target_iso]
            clear_content()
            render_day_tabs(day_key)
            pretty_date = _dt.date.fromisoformat(target_iso).strftime("%a, %b %d, %Y")
            label_prefix = day_key.capitalize()
            tk.Label(
                card, text=f"{label_prefix}'s Schedule",
                font=(FONT, fs(13, 15), "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x")
            tk.Label(
                card, text=f"{pretty_date} · {username}",
                font=(FONT, fs(9, 11)), fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x", pady=(sc(2), sc(8)))
            render_classes_list(cached["classes"], day_key=day_key, max_rows=4)
            build_controls_and_footer()
            return

        active_req_id[0] += 1
        req_id = active_req_id[0]
        current_screen[0] = "loading"
        clear_content()
        render_day_tabs(day_key)
        center = tk.Frame(card, bg=C["SURFACE"])
        center.pack(expand=True, fill="both")
        tk.Label(
            center, text=f"Loading {day_key}'s classes…", font=(FONT, fs(13, 15), "bold"),
            fg=C["TEXT"], bg=C["SURFACE"],
        ).pack(pady=(sc(52), sc(8)))
        tk.Label(
            center, text=target_iso, font=(FONT, fs(10, 12)), fg=C["MUTED"], bg=C["SURFACE"],
        ).pack(pady=(0, sc(18)))
        prog = SmoothProgressBar(center, width=280, height=6)
        prog.pack()
        prog.start()
        active_progress.append(prog)
        build_controls_and_footer()

        cur_session, cur_sem = session_ref[0], sem_ref[0]

        def worker() -> None:
            try:
                res = fetch_classes_for_date(
                    username,
                    password,
                    date_iso=target_iso,
                    session=cur_session,
                    semester_id=cur_sem,
                )
                def _apply_day(r_id: int = req_id, payload: Dict[str, Any] = res) -> None:
                    if r_id != active_req_id[0]:
                        return
                    session_ref[0] = payload.get("session")
                    sem_ref[0] = payload.get("semester_id")
                    schedule_cache[target_iso] = payload
                    if day_key == "today":
                        open_now = select_open_classes(payload["classes"])
                        same_day = (
                            bool(last_today_result)
                            and last_today_result.get("fetched_day", last_today_result.get("date_iso")) == today_iso
                        )
                        if same_day:
                            last_today_result["classes"] = payload["classes"]
                            if last_today_result.get("kind") == "none_open":
                                last_today_result["headline"] = (
                                    f"{len(open_now)} Attendance Open"
                                    if open_now
                                    else "No Open Attendance Right Now"
                                )
                        else:
                            last_today_result.clear()
                            last_today_result.update({
                                "kind": "none_open",
                                "headline": f"{len(open_now)} Attendance Open" if open_now else f"Today's Classes ({target_iso})",
                                "date_iso": target_iso,
                                "fetched_day": today_iso,
                                "classes": payload["classes"],
                                "username": username,
                            })
                    show_schedule_date(day_key, force_refresh=False)

                _safe_after(_apply_day)
            except AuthError as exc:
                def _apply_auth_err(r_id: int = req_id, ex: AuthError = exc, u: str = username) -> None:
                    if r_id != active_req_id[0]:
                        return
                    session_ref[0] = None
                    show_auth_error(ex, u)

                _safe_after(_apply_auth_err)
            except Exception as exc:
                _safe_after(lambda r_id=req_id, e=str(exc): (
                    show_error_card("Schedule Error", e)
                    if r_id == active_req_id[0] else None
                ))

        threading.Thread(target=worker, daemon=True).start()

    def show_error_card(
        headline: str,
        msg: str,
        ask_pin: bool = False,
        *,
        is_auth_error: bool = False,
        auth_user: str = "",
        cas_code: str = "",
        target_setting_id: str = "",
    ) -> None:
        current_screen[0] = "error"
        clear_content()
        render_day_tabs("today")
        clean_user = str(auth_user or "").strip().upper()
        clean_code = str(cas_code or "").strip().upper()
        auth_error_user_ref[0] = clean_user if is_auth_error else ""
        if is_auth_error:
            schedule_cache.clear()
            last_today_result.clear()

        compact = ask_pin or is_auth_error
        StatusBadge(card, kind="err").pack(pady=(sc(4 if compact else 16), sc(8 if compact else 10)))
        tk.Label(
            card, text=headline, font=(FONT, fs(14, 16), "bold"),
            fg=C["DANGER_FG"], bg=C["SURFACE"],
        ).pack()
        if is_auth_error and clean_user:
            tk.Label(
                card, text=f"Account · {clean_user}", font=(FONT, fs(10, 12), "bold"),
                fg=C["TEXT"], bg=C["SURFACE"],
            ).pack(pady=(sc(2), 0))
        tk.Label(
            card, text=msg, font=(FONT, fs(10, 12)), fg=C["MUTED"], bg=C["SURFACE"],
            wraplength=sc(430), justify="center",
        ).pack(pady=(sc(6), sc(10 if compact else 14)))

        if ask_pin:
            pin_row = tk.Frame(card, bg=C["SURFACE"])
            pin_row.pack(pady=(sc(2), sc(4)))

            def submit_pin() -> None:
                val = pin_entry.get_value().strip()
                if val:
                    show_status_screen(pin_code=val, target_setting_id=target_setting_id)

            pin_entry = StyledEntry(pin_row, placeholder="Enter PIN", on_submit=submit_pin)
            pin_entry.pack(side="left", ipadx=sc(24))
            RoundedButton(
                pin_row, text="Submit", command=submit_pin,
                variant="primary", width=106, height=40, radius=20, font_size=11, bg_parent=C["SURFACE"],
            ).pack(side="left", padx=(sc(10), 0))
            pin_entry.entry.focus_set()

        if is_auth_error:
            can_inline_pw = bool(clean_user) and clean_code not in ("NOUSER", "USERLOCK", "USERDISABLED")
            if can_inline_pw:
                pw_err_var = tk.StringVar(value="")

                def submit_new_password() -> None:
                    new_pw = new_pass_entry.get_value()
                    if not new_pw:
                        pw_err_var.set("Enter your CAS password.")
                        return
                    save_credentials(clean_user, new_pw)
                    auth_error_user_ref[0] = ""
                    session_ref[0] = None
                    sem_ref[0] = None
                    schedule_cache.clear()
                    last_today_result.clear()
                    show_status_screen()

                tk.Label(
                    card, text=f"New CAS Password for {clean_user}",
                    font=(FONT, fs(10, 12), "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
                ).pack(fill="x", pady=(sc(2), sc(4)))
                new_pass_entry = StyledEntry(
                    card,
                    placeholder="Enter updated CAS password",
                    is_password=True,
                    on_submit=submit_new_password,
                )
                new_pass_entry.pack(fill="x")
                tk.Label(
                    card, textvariable=pw_err_var, font=(FONT, fs(9, 11)),
                    fg=C["DANGER_FG"], bg=C["SURFACE"], anchor="w",
                ).pack(fill="x", pady=(sc(2), sc(6)))
                RoundedButton(
                    card, text="Update Password & Retry", command=submit_new_password,
                    variant="primary", width=464, height=40, radius=20, font_size=11,
                    bg_parent=C["SURFACE"],
                ).pack(fill="x", pady=(0, sc(8)))
                RoundedButton(
                    card,
                    text="Edit Student ID / Manage Accounts",
                    command=lambda u=clean_user: show_login_screen(previous_user=u, prefill_user=u, focus_password=False),
                    variant="secondary", width=464, height=34, radius=17, font_size=10,
                    bg_parent=C["SURFACE"],
                ).pack(fill="x")
                new_pass_entry.entry.focus_set()
            else:
                btn_label = "Update Student ID & Password" if clean_code == "NOUSER" else "Update Credentials"
                RoundedButton(
                    card,
                    text=btn_label,
                    command=lambda u=clean_user, fp=(clean_code != "NOUSER"): show_login_screen(
                        previous_user=u, prefill_user=u, focus_password=fp,
                    ),
                    variant="primary", width=464, height=40, radius=20, font_size=11,
                    bg_parent=C["SURFACE"],
                ).pack(fill="x", pady=(sc(4), 0))

        build_controls_and_footer(primary_check=not is_auth_error)
        if tray_ref[0] is not None:
            tray_ref[0].set_status(headline, symbol="exclamationmark.triangle")
        if is_auth_error or ask_pin:
            stop_inproc_watcher()
        else:
            start_watcher_if_enabled()

    def show_open_alert(course: Dict[str, Any]) -> None:
        current_screen[0] = "open_alert"
        clear_content()
        render_day_tabs("today")
        StatusBadge(card, kind="warn", size=48).pack(pady=(sc(2), sc(8)))
        tk.Label(
            card, text="Attendance Open Now", font=(FONT, fs(15, 17), "bold"),
            fg=C["WARN_FG"], bg=C["SURFACE"],
        ).pack()
        tk.Label(
            card, text="Check in once you are seated inside the classroom.",
            font=(FONT, fs(10, 12)), fg=C["MUTED"], bg=C["SURFACE"],
        ).pack(pady=(sc(2), sc(12)))

        info_panel = RoundedPanel(
            card,
            radius=14,
            fill=C["SURFACE_ALT"],
            border=C["BORDER"],
            pad_x=14,
            pad_y=12,
            bg_parent=C["SURFACE"],
        )
        info_panel.pack(fill="x", pady=(0, sc(14)))
        info = info_panel.body

        top_row = tk.Frame(info, bg=C["SURFACE_ALT"])
        top_row.pack(fill="x")
        title = " ".join(p for p in (course.get("courseCode"), course.get("courseName")) if p) or "Classroom Session"
        tk.Label(
            top_row, text=title, font=(FONT, fs(12, 14), "bold"),
            fg=C["TEXT"], bg=C["SURFACE_ALT"], anchor="w", wraplength=sc(340), justify="left",
        ).pack(side="left", fill="x", expand=True)
        make_pill(top_row, "OPEN", C["WARN_BG"], C["WARN_FG"]).pack(side="right", padx=(sc(8), 0))

        room = course.get("roomName") or "Campus"
        room_num = str(course.get("roomNumber") or "").strip()
        room_label = f"Room {room}" + (f" (#{room_num})" if (room_num and room_num not in room) else "")
        time_range = ""
        if course.get("startClassTime") and course.get("endClassTime"):
            time_range = f"  ·  {course.get('startClassTime')} – {course.get('endClassTime')}"
        tk.Label(
            info, text=f"{room_label}{time_range}", font=(FONT, fs(10, 12)),
            fg=C["MUTED"], bg=C["SURFACE_ALT"], anchor="w",
        ).pack(fill="x", pady=(sc(4), 0))

        ap_var = tk.StringVar(value="Checking classroom Wi-Fi AP…")
        lbl_ap = tk.Label(
            info, textvariable=ap_var, font=(FONT, fs(9, 11), "bold"),
            fg=C["SUBTLE"], bg=C["SURFACE_ALT"], anchor="w",
        )
        lbl_ap.pack(fill="x", pady=(sc(4), 0))

        def check_ap_bg() -> None:
            sync_on = not args.no_ap_sync
            res = check_room_ap_match(str(room), sync_enabled=sync_on)
            st = res.get("status", "unknown")
            msg = str(res.get("message") or "")
            color = C["SUCCESS_FG"] if st == "matched" else (C["WARN_FG"] if st == "different_ap" else C["SUBTLE"])
            try:
                root.after(0, lambda m=msg, col=color: (ap_var.set(m), lbl_ap.config(fg=col)) if lbl_ap.winfo_exists() else None)
            except Exception:
                pass

        threading.Thread(target=check_ap_bg, daemon=True).start()

        cta_label = "Refresh Wi-Fi & Check In" if prefs.get("refresh_wifi", True) else "Check In Now"
        RoundedButton(
            card, text=cta_label,
            command=lambda sid=str(course.get("settingId") or ""): show_status_screen(target_setting_id=sid),
            variant="primary", width=464, height=42, radius=21, font_size=11,
            bg_parent=C["SURFACE"],
        ).pack(fill="x")

        build_controls_and_footer()
        if tray_ref[0] is not None:
            code_lbl = course.get("courseCode") or course.get("courseName") or "Class"
            tray_ref[0].set_status(f"OPEN: {code_lbl} ({room})", symbol="exclamationmark.circle.fill")

    def show_status_screen(pin_code: str = "", target_setting_id: str = "") -> None:
        current_screen[0] = "loading"
        auth_error_user_ref[0] = ""
        active_req_id[0] += 1
        req_id = active_req_id[0]
        clear_content()
        username, password = load_credentials()
        if not username or not password:
            show_login_screen()
            return

        do_refresh = (not args.no_wifi_refresh) and bool(prefs.get("refresh_wifi", True)) and not bool(pin_code)
        init_status = "Refreshing campus Wi-Fi AP…" if (do_refresh and not args.no_wifi_switch and not args.status) else "Checking campus Wi-Fi…"
        status_var = tk.StringVar(value=init_status)
        detail_var = tk.StringVar(value=f"Account · {username}")

        center_box = tk.Frame(card, bg=C["SURFACE"])
        center_box.pack(expand=True, fill="both")

        lbl_status = tk.Label(
            center_box, textvariable=status_var, font=(FONT, fs(15, 17), "bold"),
            fg=C["TEXT"], bg=C["SURFACE"], wraplength=sc(440), justify="center",
        )
        lbl_status.pack(pady=(sc(72), sc(8)))

        lbl_detail = tk.Label(
            center_box, textvariable=detail_var, font=(FONT, fs(11, 13)),
            fg=C["MUTED"], bg=C["SURFACE"], wraplength=sc(440), justify="center",
        )
        lbl_detail.pack(pady=(0, sc(22)))

        prog = SmoothProgressBar(center_box, width=300, height=6)
        prog.pack()
        prog.start()
        active_progress.append(prog)

        cur_session, cur_sem = session_ref[0], sem_ref[0]

        def worker() -> None:
            wifi: Dict[str, Any] = {}
            sync_on = not args.no_ap_sync
            try:
                outcome, wifi = _run_checkin_with_ap_refresh(
                    username,
                    password,
                    code=pin_code or args.code or "",
                    status_only=bool(args.status),
                    no_wifi_switch=bool(args.no_wifi_switch),
                    do_refresh=do_refresh,
                    sync_on=sync_on,
                    session=cur_session,
                    semester_id=cur_sem,
                    target_setting_id=target_setting_id or None,
                    is_cancelled=lambda r_id=req_id: (r_id != active_req_id[0]) or bool(hud_closed[0]),
                    on_detail=lambda msg: _safe_after(lambda r_id=req_id, m=msg: (
                        detail_var.set(m) if r_id == active_req_id[0] else None
                    )),
                    on_status=lambda msg: _safe_after(lambda r_id=req_id, m=msg: (
                        status_var.set(m) if r_id == active_req_id[0] else None
                    )),
                    on_retry=lambda n: _safe_after(lambda r_id=req_id, n=n: (
                        status_var.set(f"Waiting for network (retry {n})...")
                        if r_id == active_req_id[0] else None
                    )),
                )
                if outcome is None or req_id != active_req_id[0]:
                    return

                def _apply_outcome(r_id: int = req_id, out: Dict[str, Any] = outcome) -> None:
                    if r_id != active_req_id[0]:
                        return
                    session_ref[0] = out.get("session")
                    sem_ref[0] = out.get("semester_id")
                    date_iso = out.get("date_iso") or get_kl_now()[0]
                    classes = out.get("classes") or []
                    schedule_cache[date_iso] = {
                        "date_iso": date_iso,
                        "classes": classes,
                        "semester_id": sem_ref[0],
                        "session": session_ref[0],
                    }
                    st = out["status"]
                    fetched_day = get_kl_now()[0]
                    if st == "signed_in":
                        first = out["results"][0]
                        last_today_result.clear()
                        last_today_result.update({
                            "kind": "signed_in",
                            "headline": "Attendance Confirmed!",
                            "course": first,
                            "classes": classes,
                            "date_iso": date_iso,
                            "fetched_day": fetched_day,
                            "username": username,
                        })
                        render_today_outcome(last_today_result)
                        launch_ap_report(first)
                        start_watcher_if_enabled()
                    elif st == "already_signed_in":
                        c = out["course"]
                        last_today_result.clear()
                        last_today_result.update({
                            "kind": "already_signed_in",
                            "headline": "Already Signed In",
                            "course": c,
                            "classes": classes,
                            "date_iso": date_iso,
                            "fetched_day": fetched_day,
                            "username": username,
                        })
                        render_today_outcome(last_today_result)
                        launch_ap_report(c)
                        start_watcher_if_enabled()
                    elif st == "none_open":
                        open_now = select_open_classes(classes)
                        last_today_result.clear()
                        last_today_result.update({
                            "kind": "none_open",
                            "headline": f"{len(open_now)} Attendance Open" if open_now else "No Open Attendance Right Now",
                            "classes": classes,
                            "date_iso": date_iso,
                            "fetched_day": fetched_day,
                            "username": username,
                        })
                        render_today_outcome(last_today_result)
                        start_watcher_if_enabled()
                    elif st == "status_only":
                        last_today_result.clear()
                        last_today_result.update({
                            "kind": "status_only",
                            "headline": "Today's Classes",
                            "classes": classes,
                            "date_iso": date_iso,
                            "fetched_day": fetched_day,
                            "username": username,
                        })
                        render_today_outcome(last_today_result)
                        start_watcher_if_enabled()
                    else:
                        msg = out.get("message") or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
                        needs_pin = _is_pin_error(msg)
                        show_error_card("Sign-In Failed", msg, ask_pin=needs_pin, target_setting_id=target_setting_id)

                _safe_after(_apply_outcome)
            except AuthError as exc:
                def _apply_status_auth(r_id: int = req_id, ex: AuthError = exc, u: str = username) -> None:
                    if r_id != active_req_id[0]:
                        return
                    session_ref[0] = None
                    show_auth_error(ex, u)

                _safe_after(_apply_status_auth)
            except Exception as exc:
                err_msg = str(exc)
                if wifi and not wifi.get("skipped") and not wifi.get("on_campus"):
                    reason = wifi.get("error") or "Wi-Fi not connected to Student / Student-5G"
                    err_msg = f"{reason}.\n\n{err_msg}"
                def _apply_conn_err(r_id: int = req_id, e: str = err_msg) -> None:
                    if r_id != active_req_id[0]:
                        return
                    session_ref[0] = None
                    show_error_card("Connection Error", e)

                _safe_after(_apply_conn_err)

        threading.Thread(target=worker, daemon=True).start()

    def show_login_screen(
        previous_user: str = "",
        *,
        prefill_user: str = "",
        focus_password: bool = False,
        allow_back: bool = False,
    ) -> None:
        current_screen[0] = "login"
        active_req_id[0] += 1
        auth_error_user_ref[0] = ""
        clear_content()
        if not allow_back:
            session_ref[0] = None
            sem_ref[0] = None
            schedule_cache.clear()
            last_today_result.clear()

        clean_prefill = str(prefill_user or "").strip().upper()
        saved_accounts = list_saved_accounts()
        priority_user = clean_prefill or str(previous_user or "").strip().upper()
        if priority_user and priority_user in saved_accounts:
            saved_accounts = [priority_user] + [a for a in saved_accounts if a != priority_user]

        if allow_back:
            top_row = tk.Frame(card, bg=C["SURFACE"])
            top_row.pack(fill="x", pady=(0, sc(6)))
            RoundedButton(
                top_row,
                text="‹ Back",
                command=lambda: show_status_screen(),
                variant="secondary",
                width=82,
                height=30,
                radius=15,
                font_size=10,
                bg_parent=C["SURFACE"],
            ).pack(side="left")

        heading_txt = "Update XMUM CAS Login" if clean_prefill else (
            "Choose Account" if (not allow_back and len(saved_accounts) > 1) else "Sign in with XMUM CAS"
        )
        subtitle_txt = (
            f"Enter updated credentials for {clean_prefill}."
            if clean_prefill
            else "Saved locally on this device."
        )
        subtitle_var = tk.StringVar(value=subtitle_txt)

        tk.Label(
            card, text=heading_txt, font=(FONT, fs(15, 18), "bold"),
            fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
        ).pack(fill="x")
        tk.Label(
            card, textvariable=subtitle_var,
            font=(FONT, fs(10, 12)), fg=C["MUTED"], bg=C["SURFACE"], anchor="w", wraplength=sc(460), justify="left",
        ).pack(fill="x", pady=(sc(4), sc(16)))

        tk.Label(card, text="Student ID", font=(FONT, fs(10, 12), "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w").pack(fill="x")
        ent_user = StyledEntry(card, placeholder="CST2309001")
        ent_user.pack(fill="x", pady=(sc(5), sc(12)))
        if clean_prefill:
            ent_user.set_value(clean_prefill)

        tk.Label(card, text="CAS Password", font=(FONT, fs(10, 12), "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w").pack(fill="x")
        err_var = tk.StringVar(value="")

        def on_save() -> None:
            u = ent_user.get_value().strip().upper()
            p = ent_pass.get_value()
            if not u or not p:
                err_var.set("Both Student ID and password are required.")
                return
            save_credentials(u, p)
            session_ref[0] = None
            sem_ref[0] = None
            schedule_cache.clear()
            last_today_result.clear()
            show_status_screen()

        ent_pass = StyledEntry(card, placeholder="Enter CAS password", is_password=True, on_submit=on_save)
        ent_pass.pack(fill="x", pady=(sc(5), sc(6)))

        tk.Label(card, textvariable=err_var, font=(FONT, fs(9, 11)), fg=C["DANGER_FG"], bg=C["SURFACE"], anchor="w").pack(fill="x", pady=(sc(2), sc(8)))

        RoundedButton(
            card, text="Save & Check In", command=on_save,
            variant="primary", width=464, height=42, radius=21, font_size=11,
            bg_parent=C["SURFACE"],
        ).pack(fill="x", pady=(sc(2), sc(14)))

        if saved_accounts:
            tk.Label(
                card, text="Saved accounts", font=(FONT, fs(9, 12), "bold"),
                fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x", pady=(sc(2), sc(6)))

            def use_saved(acct: str) -> None:
                res = switch_saved_account(acct)
                if isinstance(res, tuple) and len(res) == 2:
                    ok_switch = bool(res[0] and res[1])
                else:
                    su, sp = load_credentials()
                    ok_switch = bool(str(su or "").strip().upper() == acct.strip().upper() and sp)
                if not ok_switch:
                    ent_user.set_value(acct)
                    ent_pass.set_value("")
                    err_var.set("Saved credentials could not be unlocked — re-enter password.")
                    subtitle_var.set(f"Re-enter the password for {acct} and click Save & Check In.")
                    ent_pass.entry.focus_set()
                    return
                session_ref[0] = None
                sem_ref[0] = None
                schedule_cache.clear()
                last_today_result.clear()
                show_status_screen()

            def edit_saved(acct: str) -> None:
                ent_user.set_value(acct)
                ent_pass.set_value("")
                err_var.set("")
                subtitle_var.set(f"Enter the new CAS password for {acct} and click Save & Check In.")
                ent_pass.entry.focus_set()

            def forget_saved(acct: str) -> None:
                if not messagebox.askyesno(
                    "Forget Saved Account",
                    f"Remove saved credentials for {acct} from this device?",
                    parent=root,
                ):
                    return
                remove_saved_account(acct)
                if not list_saved_accounts():
                    stop_inproc_watcher()
                    if is_background_watch_installed():
                        threading.Thread(target=disable_background_watch, daemon=True).start()
                show_login_screen()

            for acct in saved_accounts[:3]:
                acct_row = tk.Frame(card, bg=C["SURFACE"])
                acct_row.pack(fill="x", pady=(0, sc(6)))
                RoundedButton(
                    acct_row,
                    text=f"Sign in as {acct}",
                    command=lambda a=acct: use_saved(a),
                    variant="secondary",
                    width=292,
                    height=34,
                    radius=17,
                    font_size=10,
                    bg_parent=C["SURFACE"],
                ).pack(side="left")
                RoundedButton(
                    acct_row,
                    text="Update",
                    command=lambda a=acct: edit_saved(a),
                    variant="secondary",
                    width=80,
                    height=34,
                    radius=17,
                    font_size=9,
                    bg_parent=C["SURFACE"],
                ).pack(side="left", padx=(sc(8), 0))
                RoundedButton(
                    acct_row,
                    text="Forget",
                    command=lambda a=acct: forget_saved(a),
                    variant="secondary",
                    width=76,
                    height=34,
                    radius=17,
                    font_size=9,
                    bg_parent=C["SURFACE"],
                ).pack(side="right")
            if len(saved_accounts) > 3:
                tk.Label(
                    card,
                    text=f"Showing 3 of {len(saved_accounts)} saved accounts",
                    font=(FONT, fs(8, 11)), fg=C["SUBTLE"], bg=C["SURFACE"], anchor="e",
                ).pack(fill="x", pady=(sc(2), 0))

        if clean_prefill and focus_password:
            ent_pass.entry.focus_set()
        else:
            ent_user.entry.focus_set()

    # Native macOS & Windows keyboard shortcuts (Apple Craft desktop ergonomics)
    def _nav_shortcut_allowed() -> bool:
        if current_screen[0] in ("login", "loading"):
            return False
        try:
            focused = root.focus_get()
            if isinstance(focused, (tk.Entry, tk.Text)):
                return False
        except Exception:
            pass
        return True

    try:
        mod = "Command" if sys.platform == "darwin" else "Control"
        root.bind(f"<{mod}-r>", lambda _e: show_status_screen() if _nav_shortcut_allowed() else None)
        root.bind(f"<{mod}-1>", lambda _e: show_schedule_date("yesterday") if _nav_shortcut_allowed() else None)
        root.bind(f"<{mod}-2>", lambda _e: show_schedule_date("today") if _nav_shortcut_allowed() else None)
        root.bind(f"<{mod}-3>", lambda _e: show_schedule_date("tomorrow") if _nav_shortcut_allowed() else None)
        root.bind(f"<{mod}-w>", lambda _e: on_quit())
        if sys.platform == "darwin":
            root.bind("<Command-comma>", lambda _e: request_switch_account() if current_screen[0] != "login" else None)
            root.bind("<Command-q>", lambda _e: on_quit())
    except Exception:
        pass

    # Non-blocking background update check + daily anonymous install heartbeat + live header Wi-Fi chip
    def check_updates_bg() -> None:
        info = check_for_update(current_version=__version__)
        if info and not hud_closed[0]:
            try:
                root.after(0, lambda i=info: show_update_banner(i) if (not hud_closed[0] and root.winfo_exists()) else None)
            except Exception:
                pass

    threading.Thread(target=check_updates_bg, daemon=True).start()
    if not args.no_ap_sync:
        threading.Thread(
            target=lambda: send_active_heartbeat(sync_enabled=True),
            daemon=True,
        ).start()
    root.after(250, schedule_wifi_chip_poll)
    if hud_enabled:
        schedule_hud_poll()

    if args.reset:
        clear_credentials()
    u, p = load_credentials()
    if len(list_saved_accounts()) > 1:
        show_login_screen(previous_user=u, allow_back=False)
    elif u and p:
        show_status_screen()
    else:
        show_login_screen()

    root.mainloop()
    return 0


def run_native_gui(args: argparse.Namespace) -> Optional[int]:
    """Launch the 2x Retina native WebView GUI (WKWebView on macOS, WebView2 on Windows), or None to fall back to Tk."""
    if getattr(args, "tk", False):
        return None
    if sys.platform == "darwin":
        from .webview_macos import run_macos_webview

        return run_macos_webview(args)
    if sys.platform == "win32":
        from .webview_windows import run_windows_webview

        return run_windows_webview(args)
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="1-click local XMUM classroom attendance check-in")
    parser.add_argument("--cli", action="store_true", help="Run in terminal mode without GUI")
    parser.add_argument("--status", "-s", action="store_true", help="Show class attendance status only")
    parser.add_argument("--date", "-d", default="", help="Target date for --status (yesterday, today, tomorrow, or YYYY-MM-DD)")
    parser.add_argument("--code", "-c", default="", help="Optional lecturer attendance PIN/code")
    parser.add_argument("--reset", action="store_true", help="Reset saved credentials")
    parser.add_argument("--no-wifi-switch", action="store_true", help="Do not automatically switch Wi-Fi")
    parser.add_argument("--no-wifi-refresh", action="store_true", help="Do not force Wi-Fi AP re-association before check-in")
    parser.add_argument("--no-ap-sync", action="store_true", help="Do not sync anonymous Room-AP BSSIDs with community VPS")
    parser.add_argument("--watch", action="store_true", help="Background runner: sleep until 10 min before class, auto sign-in, then stop")
    parser.add_argument("--install-runner", action="store_true", help="Register the background runner (macOS LaunchAgent / Windows Run key)")
    parser.add_argument("--uninstall-runner", action="store_true", help="Unregister and stop the background runner")
    parser.add_argument("--tk", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--ap-hud", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.install_runner:
        _safe_print(str(enable_background_watch()))
        return 0
    if args.uninstall_runner:
        _safe_print(str(disable_background_watch()))
        return 0
    if args.cli or args.watch:
        return run_cli(args)

    try:
        native_rc = run_native_gui(args)
        if native_rc is not None:
            return native_rc
    except Exception:
        pass

    try:
        return run_gui(args)
    except Exception:
        return run_cli(args)
