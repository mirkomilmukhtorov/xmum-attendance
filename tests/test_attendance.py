"""Comprehensive unit tests for XMUM Attendance (Windows 10/11, macOS, iOS, Android)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from server.ap_registry_server import RoomAPStore, create_server
from unittest import mock
from xmum_attendance.app import _checkin_with_retry, run_gui
from xmum_attendance.background import (
    acquire_watch_lock,
    build_macos_plist,
    build_watch_command,
    disable_background_watch,
    enable_background_watch,
    release_watch_lock,
)
from xmum_attendance.cas_rsa import encrypt_cas_password
from xmum_attendance.client import (
    AuthError,
    PortalError,
    fetch_classes_for_date,
    get_status_code,
    is_class_active_now,
    is_class_ended,
    is_open_for_student,
    is_signed_in,
    login_cas_http,
    offset_date_iso,
    prioritize_open_classes,
    run_attendance_checkin,
    select_open_classes,
)
from xmum_attendance.credentials import (
    clear_credentials,
    list_saved_accounts,
    load_credentials,
    load_prefs,
    remove_saved_account,
    save_credentials,
    save_prefs,
    switch_saved_account,
)
from xmum_attendance.notifier import (
    AttendanceWatcher,
    compute_next_poll_delay,
    is_near_class_window,
    send_notification,
)
from xmum_attendance.room_ap import (
    check_room_ap_match,
    parse_macos_wifi_summary,
    parse_windows_wifi_interface,
    report_verified_room_ap,
)
from xmum_attendance.updater import (
    check_for_update,
    detect_install_mode,
    is_allowed_download_url,
    is_newer_version,
    parse_version,
)
from xmum_attendance.wifi import (
    ensure_campus_wifi,
    is_campus_ip,
    parse_windows_profiles,
    select_student_ssid,
    should_skip_wifi_refresh,
)
from xmum_attendance.tray_macos import MacStatusTray


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.cookies = {}

    def request(self, url, method="GET", headers=None, data=None):
        return self.handler(url, method, headers or {}, data, self)

    def get_cookie(self, name):
        return self.cookies.get(name, "")


class TestAttendance(unittest.TestCase):
    def test_rsa_matches_cas_js_vectors(self):
        self.assertEqual(encrypt_cas_password(""), "")
        # Verified exact match with modules/academic/casRsa.js
        expected = (
            "13b3d46b67b4fb725c124af09718045353b5d59fad7915334c453fed372811d4"
            "7b4e734343e381cb4e5fb19d70c77a87d4bd2d24e7398f1fdeb4fda5c67ab345"
            "e0ab0aeb01afc5fd447e64b855ca44a5497251ce803a60924aab050c9452eeed"
            "e217b5491f0bfb50ef6edc1b350f3ad1a73f6058f27b39a6317670c9c0dfc3ce"
        )
        self.assertEqual(encrypt_cas_password("SecretPassword123"), expected)
        self.assertEqual(encrypt_cas_password("  SecretPassword123  "), expected)

    def test_status_helpers_handle_attendance_and_signin_status(self):
        self.assertEqual(get_status_code({"attendanceStatus": "", "signInStatus": "1"}), "1")
        self.assertTrue(is_signed_in({"attendanceStatus": "", "signInStatus": "1"}))
        self.assertFalse(is_open_for_student({"settingId": "1", "attendanceStatus": "", "signInStatus": "1"}))
        self.assertFalse(is_open_for_student({"settingId": "1", "attendanceStatus": "2"}))
        self.assertTrue(is_open_for_student({"settingId": "1", "attendanceStatus": "0"}))
        self.assertTrue(is_class_active_now({"startClassTime": "10:00", "endClassTime": "12:00"}, "10:15"))
        self.assertFalse(is_class_active_now({"startClassTime": "10:00", "endClassTime": "12:00"}, "15:00"))

    def test_login_cas_http_parses_top_level_ticket_and_rejects_bad_password(self):
        def ok_handler(url, method, headers, data, tr):
            if "/v1/tickets" in url:
                self.assertEqual(headers.get("loginToken"), "loginToken")
                return 200, {}, json.dumps({"tgt": "TGT-1", "ticket": "ST-LIVE"}).encode()
            if "/pc/shiro-cas" in url:
                tr.cookies["customsid"] = "sid-1"
                return 302, {"location": "http://acad.xmu.edu.my/#/index"}, b""
            if "/pc/tryLoginUserInfo" in url:
                tr.cookies["Authorization"] = "jwt-abc"
                return 200, {}, json.dumps({"data": {"userId": "CST2309001", "userName": "STUDENT"}}).encode()
            raise AssertionError(url)

        sess = login_cas_http("cst2309001", "SecretPassword123", transport=FakeTransport(ok_handler))
        self.assertEqual(sess["auth_token"], "jwt-abc")
        self.assertEqual(sess["extra_headers"]["loginuserid"], "CST2309001")

        def bad_handler(url, method, headers, data, tr):
            return 200, {}, json.dumps({"data": {"code": "PASSERROR"}}).encode()

        with self.assertRaises(AuthError):
            login_cas_http("cst2309001", "wrong", transport=FakeTransport(bad_handler))

    def test_run_attendance_checkin_submits_and_verifies(self):
        state = {"signed": False, "submits": 0}

        def handler(url, method, headers, data, tr):
            if "selectXnXqListTy" in url:
                return 200, {}, json.dumps({"data": [{"semester": "2026/09", "sfdqxq": "1"}]}).encode()
            if "attendanceStudent/query/opt" in url:
                return 200, {}, json.dumps({
                    "data": {
                        "records": [{
                            "arrangeDate": "2026-12-01",
                            "courseCode": "AIT103",
                            "courseName": "AI Foundations",
                            "roomName": "A1#G08",
                            "roomNumber": "88",
                            "startClassTime": "10:00",
                            "endClassTime": "12:00",
                            "settingId": "set_99",
                            "attendanceStatus": "1" if state["signed"] else "0",
                        }]
                    }
                }).encode()
            if "updateStuAttendance" in url:
                state["submits"] += 1
                payload = json.loads(data.decode())
                self.assertEqual(payload["settingId"], "set_99")
                self.assertEqual(payload["quickResponse"], "4567")
                state["signed"] = True
                return 200, {}, json.dumps({"meta": {"success": True, "statusCode": 200}, "data": True}).encode()
            raise AssertionError(url)

        sess = {"transport": FakeTransport(handler), "auth_token": "jwt", "extra_headers": {}}
        now = dt.datetime(2026, 12, 1, 10, 15, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        res = run_attendance_checkin("CST2309001", "p", code="4567", login_fn=lambda u, p: sess, now=now)
        self.assertEqual(res["status"], "signed_in")
        self.assertEqual(state["submits"], 1)
        self.assertTrue(res["results"][0]["verified"])

        # Re-run now sees already_signed_in with 0 submits
        res2 = run_attendance_checkin("CST2309001", "p", login_fn=lambda u, p: sess, now=now)
        self.assertEqual(res2["status"], "already_signed_in")
        self.assertEqual(state["submits"], 1)

    def test_wifi_selection_and_windows_macos_switching(self):
        self.assertTrue(is_campus_ip("10.68.102.2"))
        self.assertFalse(is_campus_ip("129.221.154.149"))

        # Never picks Student@APU
        self.assertEqual(select_student_ssid(["Home", "Student@APU"]), "Student")
        self.assertEqual(select_student_ssid(["Home", "Student", "Student@APU"]), "Student")
        self.assertEqual(select_student_ssid(["Student", "Student-5G"]), "Student-5G")

        win_out = (
            "Profiles on interface Wi-Fi:\n\n"
            "Group policy profiles (read only)\n"
            "---------------------------------\n"
            "    <None>\n\n"
            "User profiles\n"
            "-------------\n"
            "    All User Profile     : HomeWiFi\n"
            "    All User Profile     : Student-5G\n"
            "    All User Profile     : Student@APU\n"
        )
        self.assertEqual(parse_windows_profiles(win_out), ["HomeWiFi", "Student-5G", "Student@APU"])

        # Windows auto-switch mock
        win_cmds = []
        lookups = iter(["129.221.154.149", "10.68.102.2"])

        def mock_win_run(cmd):
            win_cmds.append(cmd)
            if cmd[:3] == ["netsh", "wlan", "show"]:
                return 0, win_out, ""
            return 0, "Connection request was completed successfully.", ""

        res = ensure_campus_wifi(
            lookup_fn=lambda _: next(lookups, "10.68.102.2"),
            run_fn=mock_win_run,
            sleep_fn=lambda _: None,
            platform="win32",
        )
        self.assertTrue(res["switched"])
        self.assertTrue(res["on_campus"])
        self.assertEqual(res["ssid"], "Student-5G")
        self.assertEqual(win_cmds[-1], ["netsh", "wlan", "connect", "name=Student-5G"])

    def test_posix_credentials_save_load_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ".xmum-attendance.env"
            save_credentials("cst2309001", "My#Pass!1", platform="darwin", posix_path=p)
            u, pw = load_credentials(env={}, platform="darwin", posix_path=p)
            self.assertEqual(u, "CST2309001")
            self.assertEqual(pw, "My#Pass!1")
            if os.name == "posix":
                self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
            # Multi-account POSIX .env save, list, switch, remove
            save_credentials("cst2309001", "My#Pass!1", platform="linux", posix_path=p)
            save_credentials("dsc2502221", "Other#Pass2", platform="linux", posix_path=p)
            self.assertEqual(load_credentials(env={}, platform="linux", posix_path=p), ("DSC2502221", "Other#Pass2"))
            self.assertEqual(list_saved_accounts(platform="linux", posix_path=p), ["DSC2502221", "CST2309001"])
            self.assertEqual(switch_saved_account("cst2309001", platform="linux", posix_path=p), ("CST2309001", "My#Pass!1"))
            self.assertEqual(load_credentials(env={}, platform="linux", posix_path=p), ("CST2309001", "My#Pass!1"))
            remove_saved_account("cst2309001", platform="linux", posix_path=p)
            self.assertEqual(load_credentials(env={}, platform="linux", posix_path=p), ("DSC2502221", "Other#Pass2"))
            clear_credentials(platform="darwin", posix_path=p)
            self.assertEqual(load_credentials(env={}, platform="darwin", posix_path=p), ("", ""))

    def test_macos_keychain_storage_and_env_migration(self):
        store = {}  # (service, account) -> secret

        def fake_security(args, stdin_text=None):
            if args[:1] == ["-i"] and stdin_text:
                parts = stdin_text.strip().split()
                acct = json.loads(parts[parts.index("-a") + 1])
                svc = json.loads(parts[parts.index("-s") + 1])
                raw_secret = bytes.fromhex(parts[parts.index("-X") + 1]).decode("utf-8")
                store[(svc, acct)] = raw_secret
                return 0, "", ""
            if args[:2] == ["delete-generic-password", "-s"]:
                svc = args[2]
                if "-a" in args:
                    acct = args[args.index("-a") + 1]
                    return (0, "", "") if store.pop((svc, acct), None) is not None else (44, "", "not found")
                keys = [k for k in store if k[0] == svc]
                if not keys:
                    return 44, "", "not found"
                for k in keys:
                    del store[k]
                return 0, "", ""
            if args[:2] == ["find-generic-password", "-s"]:
                svc = args[2]
                acct = args[args.index("-a") + 1] if "-a" in args else None
                matches = [(a, s) for (sv, a), s in store.items() if sv == svc and (acct is None or a == acct)]
                if not matches:
                    return 44, "", "not found"
                found_acct, secret = matches[0]
                if "-w" in args:
                    return 0, secret + "\n", ""
                return 0, f'keychain: "/Users/test/Library/Keychains/login.keychain-db"\n    "acct"<blob>="{found_acct}"\n', ""
            return 1, "", "unsupported"

        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / ".xmum-attendance.env"
            save_credentials("cst2309001", "pásswörd_测试!", platform="darwin", posix_path=legacy)
            self.assertTrue(legacy.is_file())

            # First load on macOS with Keychain enabled auto-migrates legacy .env & deletes plaintext file
            u, pw = load_credentials(
                env={},
                platform="darwin",
                posix_path=legacy,
                use_keychain=True,
                security_run_fn=fake_security,
            )
            self.assertEqual((u, pw), ("CST2309001", "pásswörd_测试!"))
            self.assertFalse(legacy.exists())
            self.assertIn(("xmum-attendance", "CST2309001"), store)

            # Adding a second account keeps the first saved too
            save_credentials(
                "dsc2502221",
                "a\"b\\c $!@#",
                platform="darwin",
                posix_path=legacy,
                use_keychain=True,
                security_run_fn=fake_security,
            )
            self.assertEqual(
                load_credentials(env={}, platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security),
                ("DSC2502221", "a\"b\\c $!@#"),
            )
            self.assertEqual(
                set(list_saved_accounts(platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security)),
                {"CST2309001", "DSC2502221"},
            )
            self.assertEqual(
                switch_saved_account("cst2309001", platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security),
                ("CST2309001", "pásswörd_测试!"),
            )
            self.assertEqual(
                load_credentials(env={}, platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security),
                ("CST2309001", "pásswörd_测试!"),
            )
            remove_saved_account("cst2309001", platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security)
            self.assertEqual(
                load_credentials(env={}, platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security),
                ("DSC2502221", "a\"b\\c $!@#"),
            )
            self.assertFalse(legacy.exists())

            clear_credentials(platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security)
            self.assertEqual(
                load_credentials(env={}, platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_security),
                ("", ""),
            )

    def test_mobile_scripts_parity_and_syntax(self):
        root = Path(__file__).resolve().parent.parent
        android_py = root / "mobile" / "android" / "android_checkin.py"
        # Syntax check & RSA parity
        ns = {}
        exec(compile(android_py.read_text(encoding="utf-8"), str(android_py), "exec"), ns)
        for sample in ("SecretPassword123", "My!Pass#2026"):
            self.assertEqual(ns["encrypt_cas_password"](sample), encrypt_cas_password(sample))
        self.assertTrue(ns["_is_class_active_now"]({"startClassTime": "10:00", "endClassTime": "12:00"}, "10:30"))
        self.assertFalse(ns["_is_class_active_now"]({"startClassTime": "10:00", "endClassTime": "12:00"}, "14:00"))

        ios_js = root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
        self.assertTrue(ios_js.is_file())
        if shutil.which("node"):
            subprocess.run(["node", "--check", str(ios_js)], check=True)

        self.assertTrue((root / "assets" / "icon-52.png").is_file())
        self.assertTrue((root / "assets" / "icon-64.png").is_file())

    def test_updater_versions_urls_install_modes_and_check(self):
        self.assertEqual(parse_version("v1.1.0"), (1, 1, 0))
        self.assertEqual(parse_version("1.2.3-rc1"), (1, 2, 3))
        self.assertTrue(is_newer_version("v1.2.0", "1.1.0"))
        self.assertFalse(is_newer_version("v1.1.0", "1.1.0"))
        self.assertFalse(is_newer_version("v1.0.9", "1.1.0"))

        self.assertTrue(is_allowed_download_url("https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.1.0/XMUM-Attendance-macOS.dmg"))
        self.assertTrue(is_allowed_download_url("https://objects.githubusercontent.com/some/file.dmg"))
        self.assertFalse(is_allowed_download_url("http://github.com/test.dmg"))
        self.assertFalse(is_allowed_download_url("https://evil.example.com/test.dmg"))

        mac_info = detect_install_mode(
            executable="/Applications/Attendance.app/Contents/MacOS/Attendance",
            platform="darwin",
            frozen=True,
        )
        self.assertEqual(mac_info["mode"], "macos_app")
        self.assertEqual(mac_info["app_path"].name, "Attendance.app")
        self.assertEqual(mac_info["app_path"].parent.name, "Applications")

        win_info = detect_install_mode(
            executable="C:\\Users\\Student\\Desktop\\XMUM-Attendance-Windows.exe",
            platform="win32",
            frozen=True,
        )
        self.assertEqual(win_info["mode"], "windows_exe")

        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / ".git"
            git_dir.mkdir()
            git_info = detect_install_mode(frozen=False, pkg_dir=Path(tmp))
            self.assertEqual(git_info["mode"], "git_checkout")

        payload = {
            "tag_name": "v1.2.0",
            "html_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/tag/v1.2.0",
            "body": "Bug fixes",
            "assets": [
                {
                    "name": "XMUM-Attendance-macOS.dmg",
                    "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.2.0/XMUM-Attendance-macOS.dmg",
                },
                {
                    "name": "XMUM-Attendance-Windows.exe",
                    "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.2.0/XMUM-Attendance-Windows.exe",
                },
            ],
        }
        upd = check_for_update("1.1.0", platform="darwin", fetch_fn=lambda u, h, t: (200, json.dumps(payload).encode()))
        self.assertIsNotNone(upd)
        self.assertEqual(upd["version"], "1.2.0")
        self.assertEqual(upd["asset_name"], "XMUM-Attendance-macOS.dmg")

        same = check_for_update("1.2.0", platform="darwin", fetch_fn=lambda u, h, t: (200, json.dumps(payload).encode()))
        self.assertIsNone(same)

        def boom(u, h, t):
            raise RuntimeError("offline")

        self.assertIsNone(check_for_update("1.1.0", platform="darwin", fetch_fn=boom))

    def test_wifi_force_refresh_prefs_notifier_and_watcher(self):
        # macOS force_refresh cycles Wi-Fi power even when already holding 10.x.x.x IP
        mac_cmds = []

        def mock_mac_run(cmd):
            mac_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tStudent-5G\n", ""
            return 0, "", ""

        res_mac = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=mock_mac_run,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
        )
        self.assertTrue(res_mac["switched"])
        self.assertTrue(res_mac["refreshed"])
        self.assertIn(["networksetup", "-setairportpower", "en0", "off"], mac_cmds)
        self.assertIn(["networksetup", "-setairportpower", "en0", "on"], mac_cmds)
        # Must NOT call -setairportnetwork once Auto-Join connects (prevents breaking 802.1X)
        self.assertNotIn(["networksetup", "-setairportnetwork", "en0", "Student-5G"], mac_cmds)

        # macOS force_refresh waits for DHCP 10.x.x.x IP before trusting DNS cache
        mac_dhcp_cmds = []
        mac_ips = iter([
            (0, "10.72.230.221\n", ""),  # pre-refresh campus IP
            (1, "", ""),                 # DHCP still acquiring
            (1, "", ""),                 # 802.1X/DHCP still acquiring
            (0, "10.72.230.225\n", ""),  # bound campus IP
        ])

        def mock_mac_dhcp_run(cmd):
            mac_dhcp_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tStudent-5G\n", ""
            if cmd == ["ipconfig", "getifaddr", "en0"]:
                return next(mac_ips, (0, "10.72.230.225\n", ""))
            return 0, "", ""

        res_dhcp = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=mock_mac_dhcp_run,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
        )
        self.assertTrue(res_dhcp["on_campus"])
        self.assertTrue(res_dhcp["refreshed"])
        self.assertNotIn(["networksetup", "-setairportnetwork", "en0", "Student-5G"], mac_dhcp_cmds)

        # macOS force_refresh falls back to -setairportnetwork if Auto-Join lands on non-campus Wi-Fi
        mac_fb_cmds = []
        fb_ips = iter([
            (0, "172.20.10.2\n", ""),    # pre-refresh hotspot
            (0, "172.20.10.2\n", ""),    # auto-join picked hotspot again
            (0, "10.72.230.226\n", ""),  # after -setairportnetwork switched to Student-5G
        ])

        def mock_mac_fb_run(cmd):
            mac_fb_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tStudent-5G\n", ""
            if cmd == ["ipconfig", "getifaddr", "en0"]:
                return next(fb_ips, (0, "10.72.230.226\n", ""))
            return 0, "", ""

        res_fb = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=mock_mac_fb_run,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
        )
        self.assertTrue(res_fb["on_campus"])
        self.assertIn(["networksetup", "-setairportnetwork", "en0", "Student-5G"], mac_fb_cmds)

        # Windows force_refresh disconnects before connecting even when already holding 10.x.x.x IP
        win_cmds = []

        def mock_win_run(cmd):
            win_cmds.append(cmd)
            if cmd[:3] == ["netsh", "wlan", "show"]:
                return 0, "    All User Profile     : Student-5G\n", ""
            return 0, "", ""

        res_win = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=mock_win_run,
            sleep_fn=lambda _: None,
            platform="win32",
            force_refresh=True,
        )
        self.assertTrue(res_win["switched"])
        self.assertTrue(res_win["refreshed"])
        self.assertIn(["netsh", "wlan", "disconnect"], win_cmds)
        self.assertIn(["netsh", "wlan", "connect", "name=Student-5G"], win_cmds)

        # Preferences persistence
        with tempfile.TemporaryDirectory() as tmp:
            pp = Path(tmp) / "prefs.json"
            self.assertEqual(
                load_prefs(prefs_path=pp, platform="darwin"),
                {"refresh_wifi": True, "watch_enabled": True, "sync_room_ap": True, "auto_checkin_ap": False, "auto_update": True, "class_reminders": True},
            )
            save_prefs(
                {"refresh_wifi": False, "watch_enabled": False, "sync_room_ap": False, "auto_checkin_ap": True, "auto_update": False, "class_reminders": False},
                prefs_path=pp,
                platform="darwin",
            )
            self.assertEqual(
                load_prefs(prefs_path=pp, platform="darwin"),
                {"refresh_wifi": False, "watch_enabled": False, "sync_room_ap": False, "auto_checkin_ap": True, "auto_update": False, "class_reminders": False},
            )

        # Notifier commands
        mac_notify_cmds = []
        self.assertTrue(send_notification("XMUM", 'Open "MAT315"', platform="darwin", run_fn=lambda c: (mac_notify_cmds.append(c) or 0)))
        self.assertEqual(mac_notify_cmds[0][0], "osascript")

        win_notify_cmds = []
        self.assertTrue(send_notification("XMUM", "Open 'MAT315'", platform="win32", run_fn=lambda c: (win_notify_cmds.append(c) or 0)))
        self.assertEqual(win_notify_cmds[0][0], "powershell")

        # Class window check & read-only AttendanceWatcher deduplication
        classes = [{"courseCode": "MAT315", "courseName": "Time Series", "roomName": "A2#G11", "startClassTime": "14:00", "endClassTime": "16:00", "settingId": "s1", "attendanceStatus": "0"}]
        self.assertTrue(is_near_class_window(classes, "13:52"))
        self.assertFalse(is_near_class_window(classes, "12:00"))

        calls = []
        notices = []
        opened_events = []

        def fake_check(u, p, **kw):
            calls.append(kw.get("status_only"))
            return {"status": "status_only", "date_iso": "2026-12-01", "classes": classes}

        watcher = AttendanceWatcher(
            "CST2309001", "p",
            on_open_classes=lambda new_c, _all: opened_events.extend(new_c),
            check_fn=fake_check,
            notify_fn=lambda t, m: notices.append((t, m)) or True,
            now_fn=lambda: ("2026-12-01", "14:05", 2026, 12),
        )
        _, newly_1, near_1 = watcher.poll_once()
        _, newly_2, near_2 = watcher.poll_once()
        self.assertEqual(calls, [True, True])
        self.assertTrue(near_1 and near_2)
        self.assertEqual(len(newly_1), 1)
        self.assertEqual(len(newly_2), 0)
        self.assertEqual(len(notices), 1)
        self.assertEqual(len(opened_events), 1)

    def test_room_ap_parsing_client_and_registry_server(self):
        win_out = (
            "    Name                   : Wi-Fi\n"
            "    State                  : connected\n"
            "    SSID                   : Student-5G\n"
            "    AP BSSID               : AA-BB-CC-DD-EE-11\n"
            "    Band                   : 5 GHz\n"
            "    Signal                 : 86%\n"
        )
        win_info = parse_windows_wifi_interface(win_out)
        self.assertEqual(win_info["ssid"], "Student-5G")
        self.assertEqual(win_info["bssid"], "aa:bb:cc:dd:ee:11")
        self.assertEqual(win_info["band"], "5 GHz")
        self.assertEqual(win_info["signal_pct"], 86)
        self.assertFalse(win_info["redacted"])

        mac_out = "  BSSID : <redacted>\n  SSID : <redacted>\n"
        mac_info = parse_macos_wifi_summary(mac_out)
        self.assertEqual(mac_info["bssid"], "")
        self.assertTrue(mac_info["redacted"])

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rooms.db"
            cache_path = Path(tmp) / "room_aps.json"

            # Store validation & HTTP server round-trip
            srv = create_server(host="127.0.0.1", port=0, db_path=db_path)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                # 1. Local only when sync_enabled=False
                posts = []
                r_off = report_verified_room_ap(
                    "A2#G11",
                    win_info,
                    sync_enabled=False,
                    cache_path=cache_path,
                    platform="darwin",
                    post_fn=lambda u, p, to: posts.append(u),
                )
                self.assertTrue(r_off["recorded_local"])
                self.assertFalse(r_off["synced"])
                self.assertEqual(posts, [])

                # 2. Real HTTP POST to live test server when sync_enabled=True
                r_on = report_verified_room_ap(
                    "A2#G11",
                    win_info,
                    sync_enabled=True,
                    registry_url=base_url,
                    cache_path=cache_path,
                    platform="darwin",
                )
                self.assertTrue(r_on["recorded_local"])
                self.assertTrue(r_on["synced"])
                self.assertEqual(r_on["seenCount"], 1)

                # 3. GET /health, GET room, GET lookup
                with urllib.request.urlopen(f"{base_url}/health") as resp:
                    health = json.loads(resp.read().decode())
                self.assertEqual(health, {"ok": True, "rooms": 1, "aps": 1})

                with urllib.request.urlopen(f"{base_url}/api/v1/lookup?bssid=aa:bb:cc:dd:ee:11") as resp:
                    lookup = json.loads(resp.read().decode())
                self.assertEqual(lookup["matches"][0]["roomName"], "A2#G11")

                # 4. Bad BSSID rejected with 400
                req = urllib.request.Request(
                    f"{base_url}/api/v1/rooms/report",
                    data=json.dumps({"roomName": "A2#G11", "bssid": "00:00:00:00:00:00"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()

                # 5. Match / mismatch / redacted detection
                m_ok = check_room_ap_match("A2#G11", win_info, sync_enabled=True, registry_url=base_url, cache_path=cache_path, platform="darwin")
                self.assertEqual(m_ok["status"], "matched")

                m_diff = check_room_ap_match(
                    "A2#G11",
                    {"bssid": "aa:bb:cc:dd:ee:99", "redacted": False},
                    sync_enabled=True,
                    registry_url=base_url,
                    cache_path=cache_path,
                    platform="darwin",
                )
                self.assertEqual(m_diff["status"], "different_ap")

                m_red = check_room_ap_match("A2#G11", mac_info, sync_enabled=True, registry_url=base_url, cache_path=cache_path, platform="darwin")
                self.assertEqual(m_red["status"], "redacted")

                # 6. Weak signal (<55%) ignored so corridor bleed-through never pollutes registry
                weak = report_verified_room_ap(
                    "A2#G11",
                    {"bssid": "aa:bb:cc:dd:ee:77", "signal_pct": 38, "redacted": False},
                    sync_enabled=True,
                    registry_url=base_url,
                    cache_path=cache_path,
                    platform="darwin",
                )
                self.assertFalse(weak["recorded_local"])
                self.assertEqual(weak["reason"], "weak_signal")
            finally:
                srv.shutdown()
                srv.store.close()
                srv.server_close()

    def test_multiday_schedule_back_to_back_polling_and_background(self):
        self.assertEqual(offset_date_iso("2026-12-01", -1), "2026-11-30")
        self.assertEqual(offset_date_iso("2026-12-01", 1), "2026-12-02")

        # fetch_classes_for_date reuses valid session and recovers from expired PortalError
        logins = []
        queries = []

        def fake_login(u, p):
            idx = len(logins) + 1
            logins.append(idx)
            expired_once = (idx == 1)

            def handler(url, method, headers, data, tr):
                if "selectXnXqListTy" in url:
                    return 200, {}, json.dumps({"data": [{"semester": "2026/09", "sfdqxq": "1"}]}).encode()
                if "attendanceStudent/query/opt" in url:
                    body = json.loads(data.decode())
                    d = body["param"]["arrangeDate"]
                    queries.append((idx, d))
                    if expired_once and d == "2026-12-02":
                        return 401, {}, b""
                    return 200, {}, json.dumps({
                        "data": {
                            "records": [{
                                "arrangeDate": d,
                                "courseCode": "MAT203",
                                "courseName": "Linear Algebra",
                                "roomName": "A4#G10",
                                "roomNumber": "410",
                                "startClassTime": "15:00",
                                "endClassTime": "17:00",
                                "settingId": "s_tom",
                                "attendanceStatus": "",
                            }]
                        }
                    }).encode()
                raise AssertionError(url)

            return {"transport": FakeTransport(handler), "auth_token": f"tok-{idx}", "extra_headers": {}}

        res1 = fetch_classes_for_date("CST2309001", "p", date_iso="2026-11-30", login_fn=fake_login)
        self.assertEqual(len(logins), 1)
        self.assertEqual(res1["classes"][0]["arrangeDate"], "2026-11-30")

        # Reuses session #1, sees 401 -> PortalError, transparently re-authenticates with session #2
        res2 = fetch_classes_for_date(
            "CST2309001", "p",
            date_iso="2026-12-02",
            session=res1["session"],
            semester_id=res1["semester_id"],
            login_fn=fake_login,
        )
        self.assertEqual(len(logins), 2)
        self.assertEqual(res2["classes"][0]["arrangeDate"], "2026-12-02")

        # Adaptive polling: 08:50 before 09:00 class -> 8s; back-to-back rolls to 11:00 after 09:00 signed in
        schedule = [
            {"courseCode": "C1", "startClassTime": "09:00", "endClassTime": "11:00", "attendanceStatus": "0"},
            {"courseCode": "C2", "startClassTime": "11:00", "endClassTime": "13:00", "attendanceStatus": ""},
        ]
        d_early, nxt_early = compute_next_poll_delay(schedule, "08:40", active_interval=8.0)
        self.assertEqual(d_early, 600.0)
        self.assertEqual(nxt_early["courseCode"], "C1")

        d_lead, nxt_lead = compute_next_poll_delay(schedule, "08:50", active_interval=8.0)
        self.assertEqual(d_lead, 8.0)
        self.assertEqual(nxt_lead["courseCode"], "C1")

        # Once C1 is signed in, 10:47 sleeps 3m toward 10:50, and 10:50 activates 8s for C2!
        schedule[0]["attendanceStatus"] = "1"
        d_wait_c2, nxt_c2 = compute_next_poll_delay(schedule, "10:47", active_interval=8.0)
        self.assertEqual(d_wait_c2, 180.0)
        self.assertEqual(nxt_c2["courseCode"], "C2")

        d_lead_c2, nxt_c2_active = compute_next_poll_delay(schedule, "10:50", active_interval=8.0)
        self.assertEqual(d_lead_c2, 8.0)
        self.assertEqual(nxt_c2_active["courseCode"], "C2")

        schedule[1]["attendanceStatus"] = "1"
        d_done, nxt_done = compute_next_poll_delay(schedule, "11:30", active_interval=8.0)
        self.assertEqual(d_done, 10800.0)
        self.assertIsNone(nxt_done)

        c3 = {"courseCode": "C3", "startClassTime": "14:00", "endClassTime": "16:00", "attendanceStatus": ""}
        d_far, nxt_far = compute_next_poll_delay([c3], "08:00")
        self.assertEqual(d_far, 3600.0)
        self.assertEqual(nxt_far["courseCode"], "C3")

        d_night, nxt_night = compute_next_poll_delay([], "22:00")
        self.assertEqual(d_night, 7500.0)
        self.assertIsNone(nxt_night)

        # Background plist, LaunchAgent enable/disable mock, & PID lockfile
        cmd = build_watch_command(executable="/Applications/Attendance.app/Contents/MacOS/Attendance", frozen=True)
        self.assertEqual(Path(cmd[0]).name, "Attendance")
        self.assertEqual(cmd[1], "--watch")
        plist_xml = build_macos_plist(cmd, Path("/tmp/watch.log"))
        self.assertIn("com.xmum.attendance.watch", plist_xml)
        self.assertIn("<string>--watch</string>", plist_xml)
        self.assertIn("<key>SuccessfulExit</key>", plist_xml)
        self.assertIn("<key>ThrottleInterval</key>", plist_xml)

        with tempfile.TemporaryDirectory() as tmp:
            plist_file = Path(tmp) / "com.xmum.attendance.watch.plist"
            pid_file = Path(tmp) / "watch.pid"
            lctl_cmds = []

            res_en = enable_background_watch(
                platform="darwin",
                plist_path=plist_file,
                cmd=cmd,
                run_fn=lambda c: (lctl_cmds.append(c) or (0, "", "")),
            )
            self.assertTrue(res_en["enabled"])
            self.assertTrue(plist_file.is_file())
            self.assertTrue(any(c[:2] == ["launchctl", "bootstrap"] for c in lctl_cmds))

            res_dis = disable_background_watch(
                platform="darwin",
                plist_path=plist_file,
                run_fn=lambda c: (lctl_cmds.append(c) or (0, "", "")),
            )
            self.assertFalse(res_dis["enabled"])
            self.assertFalse(plist_file.exists())

            self.assertTrue(acquire_watch_lock(pid_file))
            release_watch_lock(pid_file)
            self.assertFalse(pid_file.exists())

    def test_checkin_with_retry_only_retries_network_errors(self):
        attempts = []

        def flaky_checkin(**_kw):
            attempts.append(1)
            if len(attempts) < 3:
                raise PortalError("Network error: [Errno 8] nodename nor servname provided")
            return {"status": "none_open", "classes": [], "date_iso": "2026-12-02"}

        with mock.patch("xmum_attendance.app.run_attendance_checkin", side_effect=flaky_checkin), \
             mock.patch("xmum_attendance.app.time.sleep"):
            res = _checkin_with_retry(attempts=3, retry_delay=0.1, username="U", password="P")
        self.assertEqual(res["status"], "none_open")
        self.assertEqual(len(attempts), 3)

        auth_attempts = []

        def bad_auth(**_kw):
            auth_attempts.append(1)
            raise AuthError("bad password")

        with mock.patch("xmum_attendance.app.run_attendance_checkin", side_effect=bad_auth), \
             mock.patch("xmum_attendance.app.time.sleep"):
            with self.assertRaises(AuthError):
                _checkin_with_retry(attempts=3, retry_delay=0.1, username="U", password="P")
        self.assertEqual(len(auth_attempts), 1)

    def test_skip_wifi_refresh_and_prefetched_checkin_and_tray_noop(self):
        open_cls = [{
            "courseCode": "CST401",
            "courseName": "Software Engineering",
            "roomName": "A1#213",
            "roomNumber": "213",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s1",
            "attendanceStatus": "0",
        }]
        signed_cls = [{"courseCode": "CST401", "roomName": "A1#213", "settingId": "s1", "attendanceStatus": "1"}]

        # Skip when no classes are open
        skip_none, _ = should_skip_wifi_refresh(
            signed_cls,
            lookup_fn=lambda _: "10.68.102.2",
            platform="win32",
        )
        self.assertTrue(skip_none)

        # Skip when open class classroom AP matches
        skip_matched, reason = should_skip_wifi_refresh(
            open_cls,
            check_ap_fn=lambda room, sync_enabled=True: {"status": "matched"},
            lookup_fn=lambda _: "10.68.102.2",
            platform="win32",
        )
        self.assertTrue(skip_matched)
        self.assertIn("A1#213", reason)

        # Do NOT skip when AP is different or redacted
        skip_diff, _ = should_skip_wifi_refresh(
            open_cls,
            check_ap_fn=lambda room, sync_enabled=True: {"status": "different_ap"},
            lookup_fn=lambda _: "10.68.102.2",
            platform="win32",
        )
        self.assertFalse(skip_diff)

        # Do NOT skip when off campus
        skip_off, _ = should_skip_wifi_refresh(
            signed_cls,
            lookup_fn=lambda _: "129.221.154.149",
            platform="win32",
        )
        self.assertFalse(skip_off)

        # prefetched skips redundant fetch_classes_for_date inside run_attendance_checkin
        sess = {
            "transport": FakeTransport(lambda *a: (200, {}, json.dumps({"meta": {"success": True}, "data": True}).encode())),
            "auth_token": "tok",
            "extra_headers": {},
        }
        prefetched = {
            "status": "status_only",
            "date_iso": "2026-12-02",
            "semester_id": "2026/09",
            "classes": open_cls,
            "session": sess,
        }
        res = run_attendance_checkin(
            "CST2309001",
            "p",
            login_fn=lambda u, p: (_ for _ in ()).throw(AssertionError("should not relogin")),
            prefetched=prefetched,
            now=dt.datetime(2026, 12, 2, 10, 15, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        )
        self.assertEqual(res["status"], "signed_in")

        # Tray degrades cleanly when non-darwin
        with mock.patch("xmum_attendance.tray_macos.sys.platform", "linux"):
            tray = MacStatusTray(
                None,
                on_open=lambda: None,
                on_checkin=lambda: None,
                on_quit=lambda: None,
            )
            tray.set_status("Test")
            tray.destroy()

        # Tray _dispatch never invokes root.after synchronously on the callback stack
        called_from_threads = []
        scheduled = threading.Event()
        caller_tid = threading.get_ident()

        class FakeTrayRoot:
            def after(self, delay, fn):
                called_from_threads.append((threading.get_ident(), delay, fn))
                scheduled.set()

        with mock.patch("xmum_attendance.tray_macos.sys.platform", "linux"):
            tray_disp = MacStatusTray(
                FakeTrayRoot(),
                on_open=lambda: None,
                on_checkin=lambda: None,
                on_quit=lambda: None,
            )
            tray_disp._active = True
            tray_disp._start_dispatcher()
            marker = lambda: None
            tray_disp._dispatch(marker)
            # Must not call root.after synchronously on caller thread
            self.assertEqual(called_from_threads, [])
            self.assertTrue(scheduled.wait(timeout=2.0))
            self.assertEqual(len(called_from_threads), 1)
            self.assertNotEqual(called_from_threads[0][0], caller_tid)
            self.assertIs(called_from_threads[0][2], marker)
            tray_disp.destroy()

    def test_cas_auth_error_variants_and_watcher_stops_on_auth_error(self):
        cases = [
            ({"data": {"code": "PASSERROR"}}, "PASSERROR", "password"),
            ({"code": "nouser"}, "NOUSER", "Student ID"),
            ({"meta": {"code": "USERLOCK"}}, "USERLOCK", "locked"),
            ({"data": {"code": "USERDISABLED"}}, "USERDISABLED", "disabled"),
        ]
        for payload, expected_code, expected_word in cases:
            with self.assertRaises(AuthError) as ctx:
                login_cas_http(
                    "cst2309001",
                    "wrong",
                    transport=FakeTransport(lambda *_a, p=payload: (200, {}, json.dumps(p).encode())),
                )
            self.assertEqual(ctx.exception.cas_code, expected_code)
            self.assertIn(expected_word.lower(), str(ctx.exception).lower())

        with self.assertRaises(AuthError) as missing_ctx:
            login_cas_http("", "secret")
        self.assertEqual(missing_ctx.exception.cas_code, "MISSING")

        # AttendanceWatcher stops immediately on AuthError (prevents CAS account lockout)
        auth_calls = []
        auth_errors = []

        def failing_auth(*_a, **_kw):
            auth_calls.append(1)
            raise AuthError("bad password", cas_code="PASSERROR")

        watcher_auth = AttendanceWatcher(
            "CST2309001",
            "wrong",
            check_fn=failing_auth,
            on_error=lambda exc: auth_errors.append(exc),
            active_interval=0.01,
        )
        watcher_auth.start()
        watcher_auth._thread.join(timeout=2.0)
        self.assertEqual(len(auth_calls), 1)
        self.assertEqual(len(auth_errors), 1)
        self.assertFalse(watcher_auth.is_running())

        # Transient PortalError continues retrying until stopped
        portal_calls = []
        stop_after_two = threading.Event()

        def flaky_portal(*_a, **_kw):
            portal_calls.append(1)
            if len(portal_calls) >= 2:
                stop_after_two.set()
            raise PortalError("Network error: timeout")

        watcher_net = AttendanceWatcher(
            "CST2309001",
            "ok",
            check_fn=flaky_portal,
            active_interval=0.01,
            error_backoff=(0.01,),
            wake_check_interval=0.01,
        )
        watcher_net.start()
        self.assertTrue(stop_after_two.wait(timeout=2.0))
        watcher_net.stop()
        watcher_net.join(timeout=2.0)
        self.assertGreaterEqual(len(portal_calls), 2)

    def test_gui_auth_error_update_credentials_and_screen_variations(self):
        """Exercise real run_gui flows across AuthError variants, inline update, Switch Account, and day tabs."""

        class FakeStringVar:
            def __init__(self, value=""):
                self._val = str(value)

            def set(self, value):
                self._val = str(value)

            def get(self):
                return self._val

        class FakeWidget:
            def __init__(self, parent=None, **kw):
                self.parent = parent
                self.children = []
                self.opts = dict(kw)
                self.bindings = {}
                self._exists = True
                if parent is not None and hasattr(parent, "children"):
                    parent.children.append(self)

            def pack(self, **_kw):
                return self

            def pack_forget(self):
                return None

            def bind(self, event, cb):
                self.bindings[event] = cb

            def config(self, **kw):
                self.opts.update(kw)

            configure = config

            def cget(self, key):
                return self.opts.get(key, "")

            def winfo_children(self):
                return list(self.children)

            def winfo_exists(self):
                return self._exists

            def winfo_ismapped(self):
                return False

            def winfo_width(self):
                return int(self.opts.get("width", 100) or 100)

            def winfo_height(self):
                return int(self.opts.get("height", 40) or 40)

            def after(self, delay, fn=None):
                w = self
                while w.parent is not None:
                    w = w.parent
                return w.after(delay, fn)

            def after_cancel(self, aid):
                w = self
                while w.parent is not None:
                    w = w.parent
                return w.after_cancel(aid)

            def destroy(self):
                self._exists = False
                for child in list(self.children):
                    child.destroy()
                self.children.clear()
                if self.parent is not None and hasattr(self.parent, "children") and self in self.parent.children:
                    self.parent.children.remove(self)

        class FakeCanvas(FakeWidget):
            def __init__(self, parent=None, **kw):
                super().__init__(parent, **kw)
                self._next_id = 1

            def delete(self, *_args):
                return None

            def create_polygon(self, *_args, **_kw):
                self._next_id += 1
                return self._next_id

            def create_text(self, *_args, **_kw):
                self._next_id += 1
                return self._next_id

            def create_oval(self, *_args, **_kw):
                self._next_id += 1
                return self._next_id

            def create_line(self, *_args, **_kw):
                self._next_id += 1
                return self._next_id

            def move(self, *_args):
                return None

        class FakeEntry(FakeWidget):
            def __init__(self, parent=None, **kw):
                super().__init__(parent, **kw)
                self._value = ""
                w = self
                while w.parent is not None:
                    w = w.parent
                self._root = w

            def get(self):
                return self._value

            def insert(self, index, text):
                if index in ("end", len(self._value)):
                    self._value += text
                else:
                    idx = int(index)
                    self._value = self._value[:idx] + text + self._value[idx:]

            def delete(self, start, end=None):
                if start == 0 and end == "end":
                    self._value = ""
                else:
                    self._value = ""

            def focus_set(self):
                self._root.focused_widget = self
                cb = self.bindings.get("<FocusIn>")
                if cb is not None:
                    cb(None)

        class FakeLabel(FakeWidget):
            def rendered_text(self):
                tv = self.opts.get("textvariable")
                if tv is not None:
                    return tv.get()
                return str(self.opts.get("text") or "")

        class FakeTk(FakeWidget):
            def __init__(self):
                super().__init__(None)
                self.after_queue = []
                self.focused_widget = None
                self.driver = None

            def title(self, *_a):
                return None

            def resizable(self, *_a):
                return None

            def geometry(self, *_a):
                return None

            def protocol(self, *_a):
                return None

            def createcommand(self, *_a):
                return None

            def iconbitmap(self, *_a):
                return None

            def iconphoto(self, *_a):
                return None

            def deiconify(self):
                return None

            def lift(self):
                return None

            def attributes(self, *_a):
                return None

            def winfo_fpixels(self, _s):
                return 96.0

            def winfo_screenwidth(self):
                return 1440

            def winfo_screenheight(self):
                return 900

            def after(self, delay, fn=None):
                if delay == 0 and fn is not None and self._exists:
                    self.after_queue.append(fn)
                return f"after-{len(self.after_queue)}"

            def after_cancel(self, _aid):
                return None

            def drain_after(self):
                while self.after_queue and self._exists:
                    fn = self.after_queue.pop(0)
                    fn()

            def mainloop(self):
                self.drain_after()
                if self.driver is not None:
                    self.driver(self)

        def walk_widgets(node):
            yield node
            for child in list(getattr(node, "children", [])):
                yield from walk_widgets(child)

        def find_buttons(root):
            return [w for w in walk_widgets(root) if hasattr(w, "_command") and hasattr(w, "_text")]

        def click_button(root, label_text):
            matches = [b for b in find_buttons(root) if b._text == label_text]
            self.assertTrue(matches, f"Button {label_text!r} not found in {[b._text for b in find_buttons(root)]}")
            btn = matches[0]
            self.assertFalse(btn._disabled, f"Button {label_text!r} is disabled")
            btn._command()
            root.drain_after()

        def label_texts(root):
            return [w.rendered_text() for w in walk_widgets(root) if isinstance(w, FakeLabel) and w.rendered_text()]

        def styled_entries(root):
            return [w for w in walk_widgets(root) if hasattr(w, "get_value") and hasattr(w, "set_value")]

        def run_gui_scenario(cred_store, checkin_fn, fetch_date_fn, driver_fn, askyesno_answers=None, *, bg_installed=False, initial_prefs=None, hud_enabled=False, hud_snap=None):
            created_roots = []
            tray_events = []
            confirm_prompts = []
            watcher_events = []
            bg_events = []
            saved_prefs = []
            ap_reports = []
            answers = list(askyesno_answers or [])
            prefs_data = dict(initial_prefs or {"refresh_wifi": True, "watch_enabled": True, "sync_room_ap": True})

            class FakeTkLocal(FakeTk):
                def __init__(self):
                    super().__init__()
                    self.driver = driver_fn
                    created_roots.append(self)

            class FakeTray:
                def __init__(self, *_a, **_kw):
                    pass

                def set_status(self, text, *, symbol=None):
                    tray_events.append((text, symbol))

                def destroy(self):
                    tray_events.append(("__destroyed__", None))

            class FakeWatcher:
                def __init__(self, u, p, **kw):
                    self.u = u
                    self.p = p
                    self.notify_fn = kw.get("notify_fn")

                def start(self):
                    watcher_events.append(("start", self.u, self.p, self.notify_fn))

                def stop(self):
                    watcher_events.append(("stop", self.u, self.p))

            class SyncThread:
                def __init__(self, target=None, daemon=None, args=(), kwargs=None):
                    self._target = target
                    self._args = args
                    self._kwargs = kwargs or {}

                def start(self):
                    if self._target is not None:
                        self._target(*self._args, **self._kwargs)

            fake_tk_mod = types.ModuleType("tkinter")
            fake_tk_mod.Tk = FakeTkLocal
            fake_tk_mod.Frame = FakeWidget
            fake_tk_mod.Label = FakeLabel
            fake_tk_mod.Canvas = FakeCanvas
            fake_tk_mod.Entry = FakeEntry
            fake_tk_mod.StringVar = FakeStringVar

            def fake_photoimage(*_a, **_kw):
                raise RuntimeError("no display")

            fake_tk_mod.PhotoImage = fake_photoimage
            fake_msg_mod = types.ModuleType("tkinter.messagebox")

            def fake_askyesno(title, message, **_kw):
                confirm_prompts.append((title, message))
                return answers.pop(0) if answers else True

            fake_msg_mod.askyesno = fake_askyesno
            fake_tk_mod.messagebox = fake_msg_mod

            def fake_load_creds():
                act = cred_store["active"]
                return (act, cred_store["accounts"][act]) if act and act in cred_store["accounts"] else ("", "")

            def fake_save_creds(u, p):
                cu = u.strip().upper()
                cred_store["accounts"][cu] = p
                cred_store["active"] = cu

            def fake_list_accounts():
                act = cred_store["active"]
                accts = list(cred_store["accounts"].keys())
                return ([act] + [a for a in accts if a != act]) if act in accts else accts

            def fake_switch(acct):
                cu = acct.strip().upper()
                if cu in cred_store["accounts"]:
                    cred_store["active"] = cu
                    return cu, cred_store["accounts"][cu]
                return "", ""

            def fake_remove(acct):
                cu = acct.strip().upper()
                cred_store["accounts"].pop(cu, None)
                if cred_store["active"] == cu:
                    cred_store["active"] = next(iter(cred_store["accounts"]), "")

            def fake_clear():
                cred_store["active"] = ""
                cred_store["accounts"].clear()

            args = argparse.Namespace(
                cli=False,
                status=False,
                date="",
                code="",
                reset=False,
                no_wifi_switch=False,
                no_wifi_refresh=False,
                no_ap_sync=False,
                watch=False,
            )

            import contextlib
            patches = [
                mock.patch.dict(sys.modules, {"tkinter": fake_tk_mod, "tkinter.messagebox": fake_msg_mod}),
                mock.patch("xmum_attendance.app.threading.Thread", SyncThread),
                mock.patch("xmum_attendance.app.MacStatusTray", FakeTray),
                mock.patch("xmum_attendance.app.AttendanceWatcher", FakeWatcher),
                mock.patch("xmum_attendance.app.check_for_update", return_value=None),
                mock.patch("xmum_attendance.app.send_active_heartbeat", return_value={"sent": False, "reason": "mocked"}),
                mock.patch("xmum_attendance.app.is_ap_hud_enabled", return_value=hud_enabled),
                mock.patch(
                    "xmum_attendance.app.get_live_wifi_telemetry",
                    return_value=hud_snap or {
                        "kind": "safe",
                        "headline": "SAFE · A1#G08 · 92% (-54 dBm) · 5 GHz ch124",
                        "detail": "Student-5G · AP aa:bb:cc:dd:ee:11 · IP 10.72.213.240",
                        "redacted": False,
                        "on_campus": True,
                    },
                ),
                mock.patch("xmum_attendance.background.enable_background_watch", side_effect=lambda *a, **kw: bg_events.append("enable")),
                mock.patch("xmum_attendance.app.is_background_watch_installed", return_value=bg_installed),
                mock.patch("xmum_attendance.app.disable_background_watch", side_effect=lambda *a, **kw: bg_events.append("disable")),
                mock.patch("xmum_attendance.app.load_prefs", side_effect=lambda: dict(prefs_data)),
                mock.patch("xmum_attendance.app.save_prefs", side_effect=lambda p: saved_prefs.append(dict(p))),
                mock.patch("xmum_attendance.app.ensure_campus_wifi", return_value={"already_on_campus": True, "on_campus": True}),
                mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(True, "On campus")),
                mock.patch("xmum_attendance.app.report_verified_room_ap", side_effect=lambda room, *_a, **kw: ap_reports.append((room, kw.get("sync_enabled")))),
                mock.patch("xmum_attendance.app.load_credentials", side_effect=fake_load_creds),
                mock.patch("xmum_attendance.app.save_credentials", side_effect=fake_save_creds),
                mock.patch("xmum_attendance.app.list_saved_accounts", side_effect=fake_list_accounts),
                mock.patch("xmum_attendance.app.switch_saved_account", side_effect=fake_switch),
                mock.patch("xmum_attendance.app.remove_saved_account", side_effect=fake_remove),
                mock.patch("xmum_attendance.app.clear_credentials", side_effect=fake_clear),
                mock.patch("xmum_attendance.app.run_attendance_checkin", side_effect=checkin_fn),
                mock.patch("xmum_attendance.app.fetch_classes_for_date", side_effect=fetch_date_fn),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                rc = run_gui(args)
            self.assertEqual(rc, 0)
            self.assertNotIn("enable", bg_events)
            self.assertEqual(bg_events, [])  # GUI launch must not touch the background runner
            return created_roots[0], tray_events, confirm_prompts, watcher_events, saved_prefs, ap_reports

        # Scenario 1: PASSERROR -> inline Update Password & Retry -> success -> Yesterday/Tomorrow tabs -> Switch Account + Update
        store_1 = {"active": "CST2309001", "accounts": {"CST2309001": "wrong_pw", "DSC2502221": "other_pw"}}
        sample_cls = [{
            "courseCode": "AIT103",
            "courseName": "AI Foundations",
            "roomName": "A1#G08",
            "roomNumber": "88",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s1",
            "attendanceStatus": "1",
        }]

        def checkin_1(username="", password="", **_kw):
            if password == "wrong_pw":
                raise AuthError("CAS rejected your password for this Student ID. Update your password to continue.", cas_code="PASSERROR")
            if username == "CST2309001" and password == "good_pw":
                return {
                    "status": "none_open",
                    "date_iso": "2026-12-02",
                    "semester_id": "2026/09",
                    "classes": sample_cls,
                    "session": {"tok": 1},
                }
            if username == "DSC2502221" and password == "new_other_pw":
                return {
                    "status": "already_signed_in",
                    "date_iso": "2026-12-02",
                    "semester_id": "2026/09",
                    "course": sample_cls[0],
                    "classes": sample_cls,
                    "session": {"tok": 2},
                }
            raise AuthError("bad", cas_code="PASSERROR")

        def fetch_date_1(username, password, date_iso=None, **_kw):
            return {"status": "status_only", "date_iso": date_iso, "semester_id": "2026/09", "classes": sample_cls, "session": {"tok": 1}}

        def driver_1(root):
            # Launching with 2 saved accounts opens Choose Account first
            self.assertIn("Choose Account", label_texts(root))
            click_button(root, "Sign in as CST2309001")

            # Lands on CAS Login Rejected with inline password field & Update Password & Retry primary CTA
            labels = label_texts(root)
            self.assertIn("CAS Login Rejected", labels)
            self.assertIn("Account · CST2309001", labels)
            btns = {b._text: b._variant for b in find_buttons(root)}
            self.assertEqual(btns["Update Password & Retry"], "primary")
            self.assertEqual(btns["Check Again"], "secondary")
            self.assertIn("Edit Student ID / Manage Accounts", btns)

            # Empty inline password shows validation error without wiping credentials
            click_button(root, "Update Password & Retry")
            self.assertIn("Enter your CAS password.", label_texts(root))

            # Fill updated password inline & submit -> recovers to No Open Attendance Right Now (no NameError!)
            entries = styled_entries(root)
            self.assertEqual(len(entries), 1)
            entries[0].set_value("good_pw")
            click_button(root, "Update Password & Retry")
            self.assertEqual(store_1["accounts"]["CST2309001"], "good_pw")
            self.assertIn("No Open Attendance Right Now", label_texts(root))

            # Switch to Yesterday via raw pointer press/release without <Enter> (stationary cursor after redraw)
            y_btn = [b for b in find_buttons(root) if b._text == "Yesterday"][0]
            # Drag outside cancels click
            y_btn.bindings["<ButtonPress-1>"](types.SimpleNamespace(x=10, y=10))
            y_btn.bindings["<ButtonRelease-1>"](types.SimpleNamespace(x=999, y=999))
            self.assertIn("No Open Attendance Right Now", label_texts(root))
            # Release inside fires even without prior <Enter>
            y_btn.bindings["<ButtonPress-1>"](types.SimpleNamespace(x=10, y=10))
            y_btn.bindings["<ButtonRelease-1>"](types.SimpleNamespace(x=10, y=10))
            root.drain_after()
            self.assertIn("Yesterday's Schedule", label_texts(root))
            click_button(root, "Yesterday")
            self.assertIn("Yesterday's Schedule", label_texts(root))

            # Switch to Tomorrow tab (uncached -> cached) and back to Today without NameError
            click_button(root, "Tomorrow")
            self.assertIn("Tomorrow's Schedule", label_texts(root))
            click_button(root, "Tomorrow")
            self.assertIn("Tomorrow's Schedule", label_texts(root))
            click_button(root, "Today")
            self.assertIn("No Open Attendance Right Now", label_texts(root))

            # Normal Switch Account prompts confirmation and shows Update button per saved account
            click_button(root, "Switch Account")
            self.assertIn("Saved accounts", label_texts(root))
            update_btns = [b for b in find_buttons(root) if b._text == "Update"]
            self.assertEqual(len(update_btns), 2)
            # Click Update for second account (DSC2502221), verify Student ID is pre-filled and password focused
            update_btns[1]._command()
            login_entries = styled_entries(root)
            self.assertEqual(login_entries[0].get_value(), "DSC2502221")
            self.assertIs(root.focused_widget, login_entries[1].entry)
            login_entries[1].set_value("new_other_pw")
            click_button(root, "Save & Check In")
            self.assertEqual(store_1["accounts"]["DSC2502221"], "new_other_pw")
            signed_labels = label_texts(root)
            self.assertIn("Already Signed In", signed_labels)
            self.assertIn("Refresh Wi-Fi", signed_labels)
            self.assertNotIn("Sync APs", signed_labels)
            self.assertFalse(any("SAFE ·" in lbl or "Scanning live Wi-Fi AP" in lbl for lbl in signed_labels))

            click_button(root, "Close")

        _, trays_1, confirms_1, watchers_1, saved_prefs_1, ap_reports_1 = run_gui_scenario(
            store_1,
            checkin_1,
            fetch_date_1,
            driver_1,
            askyesno_answers=[True],
            bg_installed=True,
            initial_prefs={"refresh_wifi": True, "watch_enabled": True, "sync_room_ap": False},
        )
        self.assertEqual(len(confirms_1), 0)  # Back button makes opening Switch Account non-destructive (no modal gate)
        self.assertTrue(saved_prefs_1 and saved_prefs_1[-1].get("sync_room_ap") is True)
        self.assertIn(("A1#G08", True), ap_reports_1)
        self.assertIn(("CAS Login Rejected", "exclamationmark.triangle"), trays_1)
        from xmum_attendance.app import send_notification as app_send_notification
        self.assertIn(("start", "CST2309001", "good_pw", app_send_notification), watchers_1)
        self.assertNotIn(("start", "CST2309001", "wrong_pw", app_send_notification), watchers_1)
        self.assertIn(("stop", "DSC2502221", "new_other_pw"), watchers_1)

        # Scenario 2: NOUSER -> Switch Account skips confirmation & prefills ID; PIN prompt & Tomorrow AuthError
        store_2 = {"active": "CST9999999", "accounts": {"CST9999999": "pw1"}}
        stage = {"mode": "nouser"}

        def checkin_2(username="", password="", code="", **_kw):
            if stage["mode"] == "nouser":
                raise AuthError("XMUM CAS did not recognize this Student ID.", cas_code="NOUSER")
            if stage["mode"] == "pin" and not code:
                return {"status": "failed", "message": "Lecturer PIN code required", "classes": [], "date_iso": "2026-12-02"}
            return {
                "status": "signed_in",
                "date_iso": "2026-12-02",
                "semester_id": "2026/09",
                "results": [sample_cls[0]],
                "classes": sample_cls,
                "session": {"tok": 2},
            }

        def fetch_date_2(*_a, **_kw):
            raise AuthError("Your XMUM CAS account is temporarily locked.", cas_code="USERLOCK")

        def driver_2(root):
            # NOUSER shows Student ID Not Found & Update Student ID & Password CTA
            self.assertIn("Student ID Not Found", label_texts(root))
            btns = [b._text for b in find_buttons(root)]
            self.assertIn("Update Student ID & Password", btns)
            self.assertNotIn("Update Password & Retry", btns)

            # Clicking Switch Account from an auth error skips "Switch away?" dialog and pre-fills ID
            click_button(root, "Switch Account")
            self.assertIn("Update XMUM CAS Login", label_texts(root))
            entries = styled_entries(root)
            self.assertEqual(entries[0].get_value(), "CST9999999")

            # Fix Student ID and submit into PIN prompt flow
            stage["mode"] = "pin"
            entries[0].set_value("CST2309001")
            entries[1].set_value("pw_ok")
            click_button(root, "Save & Check In")
            self.assertIn("Sign-In Failed", label_texts(root))
            pin_entries = styled_entries(root)
            pin_entries[0].set_value("4321")
            click_button(root, "Submit")
            self.assertIn("Attendance Confirmed!", label_texts(root))

            # Clicking Tomorrow when session encounters USERLOCK shows CAS Account Locked + Update Credentials
            click_button(root, "Tomorrow")
            self.assertIn("CAS Account Locked", label_texts(root))
            self.assertIn("Update Credentials", [b._text for b in find_buttons(root)])

            click_button(root, "Close")

        _, _, confirms_2, _, _, _ = run_gui_scenario(store_2, checkin_2, fetch_date_2, driver_2)
        self.assertEqual(confirms_2, [])

        # Scenario 3: Connection Error keeps Check Again primary; Edit Student ID / Manage Accounts + USERDISABLED + >3 accounts
        store_3 = {
            "active": "CST2309001",
            "accounts": {"CST2309001": "p1", "CST2309002": "p2", "CST2309003": "p3", "CST2309004": "p4"},
        }
        mode_3 = {"state": "net_err"}

        def checkin_3(**_kw):
            if mode_3["state"] == "net_err":
                raise PortalError("Network error: offline")
            if mode_3["state"] == "disabled":
                raise AuthError("Your XMUM CAS account is disabled.", cas_code="USERDISABLED")
            return {"status": "none_open", "date_iso": "2026-12-02", "semester_id": "2026/09", "classes": sample_cls, "session": {"tok": 3}}

        def driver_3(root):
            self.assertIn("Choose Account", label_texts(root))
            click_button(root, "Sign in as CST2309001")
            self.assertIn("Connection Error", label_texts(root))
            btns = {b._text: b._variant for b in find_buttons(root)}
            self.assertEqual(btns["Check Again"], "primary")

            mode_3["state"] = "disabled"
            click_button(root, "Check Again")
            self.assertIn("CAS Account Disabled", label_texts(root))
            click_button(root, "Update Credentials")
            self.assertIn("Showing 3 of 4 saved accounts", label_texts(root))
            entries = styled_entries(root)
            self.assertEqual(entries[0].get_value(), "CST2309001")
            self.assertIs(root.focused_widget, entries[1].entry)

            mode_3["state"] = "ok"
            entries[1].set_value("p1_new")
            click_button(root, "Save & Check In")
            self.assertIn("No Open Attendance Right Now", label_texts(root))
            click_button(root, "Close")

        run_gui_scenario(store_3, checkin_3, fetch_date_1, driver_3)

        # Scenario 4: Private AP HUD enabled -> renders live AP visibility bar (never shown when disabled)
        store_4 = {"active": "CST2309001", "accounts": {"CST2309001": "good_pw"}}

        def driver_4(root):
            labels = label_texts(root)
            self.assertIn("SAFE · A1#G08 · 92% (-54 dBm) · 5 GHz ch124", labels)
            self.assertIn("Student-5G · AP aa:bb:cc:dd:ee:11 · IP 10.72.213.240", labels)
            click_button(root, "Close")

        run_gui_scenario(store_4, checkin_1, fetch_date_1, driver_4, hud_enabled=True)

    def test_watcher_wall_clock_sleep_and_error_backoff(self):
        # Wall-clock lid-close recovery: a jump in wall time exits _sleep_until on next slice
        clock = {"t": 1000.0}
        waits = []
        w = AttendanceWatcher(
            "CST2309001",
            "ok",
            check_fn=lambda *_a, **_kw: {"status": "status_only", "classes": []},
            time_fn=lambda: clock["t"],
            wake_check_interval=60.0,
        )

        def fake_wait(timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                clock["t"] += 4 * 3600
            else:
                clock["t"] += timeout
            return False

        w._stop_event.wait = fake_wait
        w._sleep_until(1000.0 + 3 * 3600)
        self.assertEqual(waits, [60.0])

        # Normal slicing splits deadline into wake_check_interval chunks + remainder
        clock["t"] = 0.0
        waits.clear()

        def fake_wait_normal(timeout=None):
            waits.append(timeout)
            clock["t"] += timeout
            return False

        w._stop_event.wait = fake_wait_normal
        w._sleep_until(150.0)
        self.assertEqual(waits, [60.0, 60.0, 30.0])

        # Error backoff outside active class window: 20 -> 60 -> 300 -> 900 -> 1800 -> 1800
        w_out = AttendanceWatcher(
            "CST2309001",
            "ok",
            now_fn=lambda: ("2026-12-02", "10:00", 2026, 12),
        )
        w_out._last_classes = []
        delays_out = []
        for n in range(1, 7):
            w_out._consecutive_errors = n
            delays_out.append(w_out._next_error_delay())
        self.assertEqual(delays_out, [20.0, 60.0, 300.0, 900.0, 1800.0, 1800.0])

        # Error backoff inside active class window caps at active_error_cap (60s)
        w_in = AttendanceWatcher(
            "CST2309001",
            "ok",
            now_fn=lambda: ("2026-12-02", "14:05", 2026, 12),
        )
        w_in._last_classes = [{"courseCode": "C", "startClassTime": "14:00", "endClassTime": "16:00", "attendanceStatus": ""}]
        delays_in = []
        for n in range(1, 4):
            w_in._consecutive_errors = n
            delays_in.append(w_in._next_error_delay())
        self.assertEqual(delays_in, [20.0, 60.0, 60.0])

        # Transient empty query/opt response mid-day preserves _last_classes and raises PortalError instead of 3h sleep
        class_list = [{"courseCode": "CST401*", "courseName": "SE", "roomName": "A1#213", "startClassTime": "10:00", "endClassTime": "12:00", "settingId": None, "attendanceStatus": ""}]
        state = {"empty": False}
        w_glitch = AttendanceWatcher(
            "CST2309001",
            "ok",
            check_fn=lambda *_a, **_kw: {"status": "status_only", "date_iso": "2026-12-09", "classes": [] if state["empty"] else class_list},
            now_fn=lambda: ("2026-12-09", "10:03", 2026, 12),
        )
        w_glitch._session = {"tok": 1}
        w_glitch.poll_once()
        self.assertEqual(w_glitch._last_delay, 8.0)
        state["empty"] = True
        with self.assertRaises(PortalError):
            w_glitch.poll_once()
        self.assertEqual(w_glitch._last_classes, class_list)
        self.assertIsNone(w_glitch._session)

        # fetch_daily_classes rejects HTTP 200 meta.success=false or non-dict data
        from xmum_attendance.client import fetch_daily_classes
        bad_session_meta = {
            "auth_token": "jwt",
            "extra_headers": {},
            "transport": FakeTransport(lambda *_a, **_kw: (200, {}, json.dumps({"meta": {"success": False, "statusCode": 200, "message": "expired"}, "data": False}).encode())),
        }
        with self.assertRaises(PortalError):
            fetch_daily_classes(bad_session_meta, date_iso="2026-12-09", semester_id="2026/09")
        bad_session_data = {
            "auth_token": "jwt",
            "extra_headers": {},
            "transport": FakeTransport(lambda *_a, **_kw: (200, {}, json.dumps({"meta": {"success": True, "statusCode": 200}, "data": None}).encode())),
        }
        with self.assertRaises(PortalError):
            fetch_daily_classes(bad_session_data, date_iso="2026-12-09", semester_id="2026/09")

    def test_ios_smart_wifi_refresh_and_ap_sync(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        root = Path(__file__).resolve().parent.parent
        ios_js = root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
        expected_rsa = encrypt_cas_password("SecretPassword123")

        js_test = r"""
const assert = require("assert");
const mod = require(process.argv[1]);
const expectedRsa = process.argv[2];

(async () => {
  // 1. RSA parity & normalization helpers
  assert.strictEqual(mod.encryptCasPassword("SecretPassword123"), expectedRsa);
  assert.strictEqual(mod.normalizeBssid("AA-BB-CC-DD-EE-11"), "aa:bb:cc:dd:ee:11");
  assert.strictEqual(mod.normalizeBssid("4:18:d6:a:0:c"), "04:18:d6:0a:00:0c");
  assert.strictEqual(mod.normalizeBssid("<redacted>"), "");
  assert.strictEqual(mod.normalizeBssid("00:00:00:00:00:00"), "");
  assert.strictEqual(mod.normalizeBssid("ff:ff:ff:ff:ff:ff"), "");

  assert.strictEqual(mod.rssiToSignalPct(-50), 100);
  assert.strictEqual(mod.rssiToSignalPct(-60), 80);
  assert.strictEqual(mod.rssiToSignalPct(-72), 56);
  assert.strictEqual(mod.rssiToSignalPct(-73), 54);
  assert.strictEqual(mod.rssiToSignalPct("-65 dBm"), 70);
  assert.strictEqual(mod.rssiToSignalPct(0), null);
  assert.strictEqual(mod.rssiToSignalPct(""), null);

  assert.strictEqual(mod.isCampusSsid("Student"), true);
  assert.strictEqual(mod.isCampusSsid("Student-5G"), true);
  assert.strictEqual(mod.isCampusSsid("student 5g"), true);
  assert.strictEqual(mod.isCampusSsid("Student@APU"), false);
  assert.strictEqual(mod.isCampusSsid("HomeWiFi"), false);
  assert.strictEqual(mod.isCampusSsid(""), false);

  // 2. Shortcut parameter parsing (backwards-compatible strings + JSON + Dictionary)
  assert.strictEqual(mod.parseShortcutParam(undefined).mode, "checkin");
  assert.strictEqual(mod.parseShortcutParam("reset").reset, true);
  assert.strictEqual(mod.parseShortcutParam("smart").mode, "smart");
  assert.strictEqual(mod.parseShortcutParam("4567").pin, "4567");
  const fromJson = mod.parseShortcutParam(
    JSON.stringify({ mode: "smart", ssid: "Student-5G", bssid: "4:18:d6:a:0:c", rssi: "-58", syncAp: "false" })
  );
  assert.strictEqual(fromJson.mode, "smart");
  assert.strictEqual(fromJson.ssid, "Student-5G");
  assert.strictEqual(fromJson.bssid, "04:18:d6:0a:00:0c");
  assert.strictEqual(fromJson.signalPct, 84);
  assert.strictEqual(fromJson.band, "5 GHz");
  assert.strictEqual(fromJson.syncAp, false);

  const fromDict = mod.parseShortcutParam({ Mode: "SMART", "Network Name": "Student", BSSID: "aa:bb:cc:dd:ee:11", Channel: 6 });
  assert.strictEqual(fromDict.mode, "smart");
  assert.strictEqual(fromDict.band, "2.4 GHz");
  assert.strictEqual(fromDict.syncAp, true);

  // 3. checkRoomApMatch (off-campus, local hit skips VPS, remote hit caches locally, mismatch, unknown)
  const offRes = await mod.checkRoomApMatch("A2#G11", { ssid: "HomeWiFi", bssid: "aa:bb:cc:dd:ee:11" });
  assert.strictEqual(offRes.status, "off_campus");
  assert.strictEqual(offRes.matched, false);

  let remoteFetches = 0;
  let memCache = { "A2#G11": [{ roomName: "A2#G11", bssid: "aa:bb:cc:dd:ee:11", seenCount: 1 }] };
  const localHit = await mod.checkRoomApMatch(
    "A2#G11",
    { ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11" },
    {
      loadCache: () => memCache,
      saveCache: (c) => { memCache = c; },
      fetchRoomAps: async () => { remoteFetches++; return []; },
    }
  );
  assert.strictEqual(localHit.matched, true);
  assert.strictEqual(localHit.source, "local");
  assert.strictEqual(remoteFetches, 0);

  memCache = {};
  const remoteHit = await mod.checkRoomApMatch(
    "A2#G11",
    { ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:22", signalPct: 82 },
    {
      loadCache: () => memCache,
      saveCache: (c) => { memCache = c; },
      fetchRoomAps: async () => { remoteFetches++; return [{ bssid: "aa:bb:cc:dd:ee:22" }]; },
    }
  );
  assert.strictEqual(remoteHit.matched, true);
  assert.strictEqual(remoteHit.source, "registry");
  assert.strictEqual(remoteFetches, 1);
  assert.strictEqual(memCache["A2#G11"][0].bssid, "aa:bb:cc:dd:ee:22");

  const diffRes = await mod.checkRoomApMatch(
    "A2#G11",
    { ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99" },
    {
      loadCache: () => memCache,
      fetchRoomAps: async () => [],
    }
  );
  assert.strictEqual(diffRes.status, "different_ap");
  assert.strictEqual(diffRes.matched, false);

  // 4. executeAttendanceFlow end-to-end scenarios
  const openCls = {
    courseCode: "MAT315",
    courseName: "Time Series",
    roomName: "A2#G11",
    roomNumber: "211",
    startClassTime: "10:00",
    endClassTime: "12:00",
    settingId: "s_1",
    attendanceStatus: "0",
  };
  const signedCls = { ...openCls, attendanceStatus: "1" };

  function makeDeps(overrides = {}) {
    const state = {
      submits: [],
      notices: [],
      outputs: [],
      posts: [],
      cache: overrides.initialCache || {},
      signed: false,
    };
    const deps = {
      creds: { username: "CST2309001", password: "pw" },
      interactive: false,
      loginCas: async () => ({ authToken: "tok" }),
      fetchSemester: async () => "2026/09",
      fetchClasses: async () => (state.signed ? [signedCls] : [openCls]),
      submitAttendance: async (_s, payload) => {
        state.submits.push(payload);
        state.signed = true;
        return { meta: { success: true }, data: true };
      },
      notify: async (t, b) => {
        state.notices.push([t, b]);
        state.outputs.push(`${t}: ${b}`);
      },
      setShortcutOutput: (v) => state.outputs.push(v),
      loadCache: () => state.cache,
      saveCache: (c) => { state.cache = c; },
      fetchRoomAps: async () => [],
      postRoomAp: async (p) => { state.posts.push(p); return { ok: true }; },
      nowDate: () => new Date("2026-12-03T02:15:00Z"),
      sleepFn: async () => {},
      ...overrides,
    };
    return { deps, state };
  }

  // 4a. Smart mode: no open class -> skips refresh, 0 submits
  {
    const { deps, state } = makeDeps({ fetchClasses: async () => [] });
    const r = await mod.executeAttendanceFlow(mod.parseShortcutParam({ mode: "smart", ssid: "", bssid: "" }), deps);
    assert.strictEqual(r.outcome, "no_open_class");
    assert.notStrictEqual(r.output, mod.REFRESH_WIFI_TOKEN);
    assert.strictEqual(state.submits.length, 0);
  }

  // 4b. Smart mode: already signed in -> skips refresh, 0 submits
  {
    const { deps, state } = makeDeps({ fetchClasses: async () => [signedCls] });
    const r = await mod.executeAttendanceFlow(mod.parseShortcutParam({ mode: "smart", ssid: "", bssid: "" }), deps);
    assert.strictEqual(r.outcome, "already_signed_in");
    assert.notStrictEqual(r.output, mod.REFRESH_WIFI_TOKEN);
    assert.strictEqual(state.submits.length, 0);
  }

  // 4c. Smart mode: open class + sticky corridor AP (different BSSID) -> returns REFRESH_WIFI, 0 submits, 0 notices
  {
    const { deps, state } = makeDeps({
      initialCache: { "A2#G11": [{ bssid: "aa:bb:cc:dd:ee:11" }] },
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "smart", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99", rssi: -60 }),
      deps
    );
    assert.strictEqual(r.outcome, "refresh_wifi");
    assert.strictEqual(r.reason, "different_ap");
    assert.strictEqual(state.outputs[0], mod.REFRESH_WIFI_TOKEN);
    assert.strictEqual(state.submits.length, 0);
    assert.strictEqual(state.notices.length, 0);
  }

  // 4d. Smart mode: open class + matched classroom AP -> signs in immediately in Pass 1 (0 Wi-Fi toggles!)
  {
    const { deps, state } = makeDeps({
      fetchRoomAps: async () => [{ bssid: "aa:bb:cc:dd:ee:11" }],
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "smart", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }),
      deps
    );
    assert.strictEqual(r.outcome, "signed_in");
    assert.strictEqual(state.submits.length, 1);
    assert.strictEqual(state.posts.length, 1);
    assert.strictEqual(state.posts[0].roomName, "A2#G11");
    assert.strictEqual(state.posts[0].signalPct, 90);
    assert.strictEqual(state.notices.length, 1);
    assert.notStrictEqual(state.outputs[state.outputs.length - 1], mod.REFRESH_WIFI_TOKEN);
  }

  // 4e. Smart mode: matched AP but portal rejects (non-PIN) while still open -> returns REFRESH_WIFI
  {
    const { deps, state } = makeDeps({
      initialCache: { "A2#G11": [{ bssid: "aa:bb:cc:dd:ee:11" }] },
      submitAttendance: async () => ({ meta: { success: false, message: "Not in classroom Wi-Fi range" }, data: false }),
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "smart", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }),
      deps
    );
    assert.strictEqual(r.outcome, "refresh_wifi");
    assert.strictEqual(r.reason, "submit_rejected_on_matched_ap");
    assert.strictEqual(state.notices.length, 0);
  }

  // 4f. Smart mode: matched AP but PIN required -> notifies failure, does NOT trigger pointless Wi-Fi refresh
  {
    const { deps, state } = makeDeps({
      initialCache: { "A2#G11": [{ bssid: "aa:bb:cc:dd:ee:11" }] },
      submitAttendance: async () => ({ meta: { success: false, message: "Invalid attendance PIN code" }, data: false }),
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "smart", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }),
      deps
    );
    assert.strictEqual(r.outcome, "failed");
    assert.notStrictEqual(r.output, mod.REFRESH_WIFI_TOKEN);
    assert.strictEqual(state.notices.length, 1);
  }

  // 4g. Smart mode: network error (e.g. Wi-Fi Off) -> returns REFRESH_WIFI so Shortcut turns Wi-Fi On
  {
    const { deps, state } = makeDeps({
      loginCas: async () => { throw new Error("The Internet connection appears to be offline."); },
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "smart", ssid: "", bssid: "" }),
      deps
    );
    assert.strictEqual(r.outcome, "refresh_wifi");
    assert.strictEqual(r.reason, "network_error");
    assert.strictEqual(state.notices.length, 0);
  }

  // 4h. Smart mode: bad CAS password -> auth_error, never returns REFRESH_WIFI
  {
    const { deps, state } = makeDeps({
      loginCas: async () => {
        const e = new Error("CAS login failed.");
        e.code = "ACAD_INVALID_LOGIN";
        throw e;
      },
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "smart", ssid: "Student", bssid: "" }),
      deps
    );
    assert.strictEqual(r.outcome, "auth_error");
    assert.strictEqual(state.notices.length, 1);
  }

  // 4i. Checkin mode (Pass 2 after Wi-Fi refresh): retries transient login glitch, verifies, and syncs AP
  {
    let loginTries = 0;
    const { deps, state } = makeDeps({
      loginCas: async () => {
        loginTries++;
        if (loginTries === 1) throw new Error("The network connection was lost.");
        return { authToken: "tok2" };
      },
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "checkin", ssid: "Student-5G", bssid: "4:18:d6:a:0:c", rssi: -58 }),
      deps
    );
    assert.strictEqual(r.outcome, "signed_in");
    assert.strictEqual(loginTries, 2);
    assert.strictEqual(state.posts.length, 1);
    assert.strictEqual(state.posts[0].bssid, "04:18:d6:0a:00:0c");
    assert.strictEqual(state.posts[0].signalPct, 84);
    assert.strictEqual(state.cache["A2#G11"][0].bssid, "04:18:d6:0a:00:0c");
  }

  // 4j. Checkin mode: weak signal (<55%) still checks in but does NOT pollute local cache or VPS
  {
    const { deps, state } = makeDeps();
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "checkin", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:77", rssi: -80 }),
      deps
    );
    assert.strictEqual(r.outcome, "signed_in");
    assert.strictEqual(state.posts.length, 0);
    assert.strictEqual(state.cache["A2#G11"], undefined);
  }

  // 4k. Default smart mode inference for loop shortcut ({attempt, maxAttempts, ssid, bssid, rssi} with no mode key)
  {
    const p1 = mod.parseShortcutParam({ attempt: "1", maxAttempts: "3", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99", rssi: -58 });
    assert.strictEqual(p1.mode, "smart");
    assert.strictEqual(p1.attempt, 1);
    assert.strictEqual(p1.maxAttempts, 3);
    assert.strictEqual(p1.syncAp, true);
  }

  // 4l. Full 3-attempt loop with Room-AP Recheck:
  //     Attempt 1: wrong AP -> caches VPS APs & returns REFRESH_WIFI
  //     Attempt 2: STILL wrong AP -> RECHECKS Room AP & returns REFRESH_WIFI again (0 submits!)
  //     Attempt 3: landed on classroom AP -> matches local cache & signs in + syncs AP
  {
    let vpsFetches = 0;
    const { deps, state } = makeDeps({
      fetchRoomAps: async () => {
        vpsFetches++;
        return [{ bssid: "aa:bb:cc:dd:ee:11", ssid: "Student-5G", band: "5 GHz", seenCount: 4 }];
      },
    });
    const r1 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99", rssi: -60 }),
      deps
    );
    assert.strictEqual(r1.outcome, "refresh_wifi");
    assert.strictEqual(r1.reason, "different_ap");
    assert.strictEqual(vpsFetches, 1);
    assert.strictEqual(state.cache["A2#G11"][0].bssid, "aa:bb:cc:dd:ee:11");
    assert.strictEqual(state.submits.length, 0);
    assert.strictEqual(state.notices.length, 0);

    const r2 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 2, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99", rssi: -61 }),
      deps
    );
    assert.strictEqual(r2.outcome, "refresh_wifi");
    assert.strictEqual(r2.reason, "recheck_different_ap");
    assert.strictEqual(vpsFetches, 2);
    assert.strictEqual(state.submits.length, 0);
    assert.strictEqual(state.notices.length, 0);

    const r3 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 3, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -52 }),
      deps
    );
    assert.strictEqual(r3.outcome, "signed_in");
    assert.strictEqual(r3.apMatch.status, "matched");
    assert.strictEqual(state.submits.length, 1);
    assert.strictEqual(state.posts.length, 1);
    assert.strictEqual(state.posts[0].bssid, "aa:bb:cc:dd:ee:11");
  }

  // 4m. Attempt 2 recheck for brand-new unmapped room (unknown, on Student-5G) submits immediately & teaches VPS
  {
    const { deps, state } = makeDeps();
    const r1 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:55", rssi: -55 }),
      deps
    );
    assert.strictEqual(r1.outcome, "refresh_wifi");
    assert.strictEqual(r1.reason, "unknown");
    assert.strictEqual(state.submits.length, 0);

    const r2 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 2, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:55", rssi: -54 }),
      deps
    );
    assert.strictEqual(r2.outcome, "signed_in");
    assert.strictEqual(state.submits.length, 1);
    assert.strictEqual(state.posts.length, 1);
    assert.strictEqual(state.posts[0].bssid, "aa:bb:cc:dd:ee:55");
  }

  // 4n. Off-campus on Attempt 2 -> refreshes again; still off-campus on Attempt 3 -> fails cleanly without submitting
  {
    const { deps, state } = makeDeps();
    const r2 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 2, maxAttempts: 3, ssid: "HomeWiFi", bssid: "aa:bb:cc:dd:ee:99", rssi: -55 }),
      deps
    );
    assert.strictEqual(r2.outcome, "refresh_wifi");
    assert.strictEqual(r2.reason, "recheck_off_campus");
    assert.strictEqual(state.submits.length, 0);

    const r3 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 3, maxAttempts: 3, ssid: "HomeWiFi", bssid: "aa:bb:cc:dd:ee:99", rssi: -55 }),
      deps
    );
    assert.strictEqual(r3.outcome, "failed");
    assert.strictEqual(r3.reason, "off_campus");
    assert.strictEqual(state.submits.length, 0);
    assert.strictEqual(state.notices.length, 1);
  }

  // 4o. Final Attempt 3 still on different AP -> tries submit; if rejected, includes AP mismatch details
  {
    let submitCount = 0;
    const { deps, state } = makeDeps({
      initialCache: { "A2#G11": [{ bssid: "aa:bb:cc:dd:ee:11" }] },
      submitAttendance: async () => {
        submitCount++;
        return { meta: { success: false, message: "Outside classroom range" }, data: false };
      },
    });
    const r3 = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 3, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99", rssi: -58 }),
      deps
    );
    assert.strictEqual(r3.outcome, "failed");
    assert.strictEqual(submitCount, 1);
    assert.ok(r3.output.includes("aa:bb:cc:dd:ee:99"), r3.output);
    assert.ok(r3.output.includes("A2#G11"), r3.output);
  }

  // 4p. Already signed in with valid campus Wi-Fi still records & syncs verified Room AP
  {
    const { deps, state } = makeDeps({ fetchClasses: async () => [signedCls] });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }),
      deps
    );
    assert.strictEqual(r.outcome, "already_signed_in");
    assert.strictEqual(state.posts.length, 1);
    assert.strictEqual(state.posts[0].roomName, "A2#G11");
    assert.strictEqual(state.posts[0].bssid, "aa:bb:cc:dd:ee:11");
    assert.ok(!r.output.includes("\nAP:"), "Default users must not see private AP HUD line");
  }

  // 4q. Private AP HUD opt-in on iPhone: appends live AP telemetry only when hudEnabled=true; hud-on/hud-off parse cleanly
  {
    assert.strictEqual(mod.parseShortcutParam("hud-on").hudToggle, "on");
    assert.strictEqual(mod.parseShortcutParam("hud-off").hudToggle, "off");
    const { deps } = makeDeps({
      hudEnabled: true,
      initialCache: { "A2#G11": [{ bssid: "aa:bb:cc:dd:ee:11" }] },
    });
    const r = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }),
      deps
    );
    assert.strictEqual(r.outcome, "signed_in");
    assert.ok(r.output.includes("AP: SAFE (A2#G11)"), r.output);
    assert.ok(r.output.includes("90% (-55 dBm)"), r.output);
    assert.ok(r.output.includes("aa:bb:cc:dd:ee:11"), r.output);
  }

  // 4r. Private Live AP Radar mode (mode: "hud"): read-only (0 submits), reports SAFE vs WRONG AP
  {
    const { deps, state } = makeDeps({
      initialCache: { "A2#G11": [{ bssid: "aa:bb:cc:dd:ee:11" }] },
    });
    const rSafe = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "hud", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -56 }),
      deps
    );
    assert.strictEqual(rSafe.outcome, "hud");
    assert.strictEqual(rSafe.apMatch.status, "matched");
    assert.strictEqual(state.submits.length, 0);
    assert.ok(rSafe.output.includes("SAFE (A2#G11)"), rSafe.output);

    const rWrong = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "hud", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:99", rssi: -68 }),
      deps
    );
    assert.strictEqual(rWrong.outcome, "hud");
    assert.strictEqual(rWrong.apMatch.status, "different_ap");
    assert.strictEqual(state.submits.length, 0);
    assert.ok(rWrong.output.includes("WRONG AP (A2#G11)"), rWrong.output);
  }

  // 4r-2. Skipped earlier class (studentCourseSign="2" / ended) never blocks signing into active second class
  {
    const skippedMorning = {
      arrangeDate: "2026-12-16",
      courseCode: "CST401*",
      courseName: "Software Engineering",
      roomName: "A1#213",
      roomNumber: "175",
      startClassTime: "10:00",
      endClassTime: "12:00",
      settingId: "s_morning",
      attendanceStatus: "0",
      studentCourseSign: "2",
    };
    const activeAfternoon = {
      arrangeDate: "2026-12-16",
      courseCode: "MAT203",
      courseName: "Statistics",
      roomName: "A4#G10",
      roomNumber: "140",
      startClassTime: "15:00",
      endClassTime: "17:00",
      settingId: "s_afternoon",
      attendanceStatus: "0",
      studentCourseSign: "1",
    };
    const now1512 = { dateISO: "2026-12-16", timeHHMM: "15:12" };
    assert.strictEqual(mod.isClassEnded(skippedMorning, now1512), true);
    assert.strictEqual(mod.isOpenForStudent(skippedMorning, now1512), false);
    assert.strictEqual(mod.isOpenForStudent(activeAfternoon, now1512), true);

    let signedAfternoon = false;
    const { deps, state } = makeDeps({
      initialCache: {
        "A1#213": [{ bssid: "aa:bb:cc:dd:ee:01" }],
        "A4#G10": [{ bssid: "aa:bb:cc:dd:ee:02" }],
      },
      fetchClasses: async () => [
        skippedMorning,
        signedAfternoon ? { ...activeAfternoon, attendanceStatus: "1" } : activeAfternoon,
      ],
      submitAttendance: async (_s, payload) => {
        state.submits.push(payload);
        assert.strictEqual(payload.settingId, "s_afternoon", "Must NOT submit skipped morning class");
        signedAfternoon = true;
        return { meta: { success: true }, data: true };
      },
      nowDate: () => new Date("2026-12-16T07:12:00Z"), // 15:12 MYT
    });

    const rSign = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:02", rssi: -55 }),
      deps
    );
    assert.strictEqual(rSign.outcome, "signed_in");
    assert.strictEqual(state.submits.length, 1);
    assert.strictEqual(state.submits[0].settingId, "s_afternoon");
    assert.strictEqual(state.posts[0].roomName, "A4#G10");

    // Re-running after signing into afternoon class must report already_signed_in (0 submits), not try skipped morning class!
    const rAgain = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:02", rssi: -55 }),
      deps
    );
    assert.strictEqual(rAgain.outcome, "already_signed_in");
    assert.strictEqual(state.submits.length, 1);

    // Simultaneous open classes (back-to-back at 12:00): prioritizes currently starting 12:00 class / matched AP and falls back on failure
    const backToBack1 = { ...skippedMorning, studentCourseSign: "1" };
    const backToBack2 = { ...activeAfternoon, startClassTime: "12:00", endClassTime: "14:00" };
    const ordered = mod.prioritizeOpenClasses([backToBack1, backToBack2], "12:00");
    assert.strictEqual(ordered[0].settingId, "s_afternoon");

    const fbSubmits = [];
    let fbSigned = false;
    const { deps: fbDeps } = makeDeps({
      fetchClasses: async () => [
        backToBack1,
        fbSigned ? { ...backToBack2, attendanceStatus: "1" } : backToBack2,
      ],
      submitAttendance: async (_s, payload) => {
        fbSubmits.push(payload.settingId);
        if (payload.settingId === "s_morning") {
          return { meta: { success: false, message: "Wrong classroom" }, data: false };
        }
        fbSigned = true;
        return { meta: { success: true }, data: true };
      },
      nowDate: () => new Date("2026-12-16T03:58:00Z"), // 11:58 MYT: morning still in [10:00,12:00], afternoon opens early
    });
    const rFb = await mod.executeAttendanceFlow(
      mod.parseShortcutParam({ mode: "checkin", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:02", rssi: -55 }),
      fbDeps
    );
    assert.strictEqual(rFb.outcome, "signed_in");
    assert.ok(fbSubmits.includes("s_afternoon"), fbSubmits.join(","));
  }

  // 4s. iOS self-updater: semver, URL allowlist, payload validation, 24h throttle, and safe overwrite
  {
    const expectedVersion = process.argv[3];
    assert.strictEqual(mod.SCRIPT_VERSION, expectedVersion, "SCRIPT_VERSION must match xmum_attendance.__version__");
    assert.strictEqual(mod.parseShortcutParam("update").mode, "update");
    assert.strictEqual(mod.isNewerVersion("v1.7.0", "1.6.6"), true);
    assert.strictEqual(mod.isNewerVersion("v1.6.6", "1.6.6"), false);
    assert.strictEqual(mod.isAllowedUpdateUrl("https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.7.0/XMUM-Attendance-Scriptable.js"), true);
    assert.strictEqual(mod.isAllowedUpdateUrl("http://github.com/evil.js"), false);
    assert.strictEqual(mod.isAllowedUpdateUrl("https://evil.example.com/XMUM-Attendance-Scriptable.js"), false);

    let meta = {};
    let written = "";
    const fakeCode = "// Variables used by Scriptable.\n" + "const SCRIPT_VERSION = '1.7.0';\nfunction executeAttendanceFlow(){}\nfunction encryptCasPassword(){}\n" + "a".repeat(6000);

    // Rejects untrusted download host
    const uBadHost = await mod.checkAndApplySelfUpdate({
      currentVersion: "1.6.6",
      force: true,
      nowMs: () => 1000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      fetchRelease: async () => ({
        tag_name: "v1.7.0",
        assets: [{ name: "XMUM-Attendance-Scriptable.js", browser_download_url: "https://evil.example.com/x.js" }],
      }),
      downloadScript: async () => fakeCode,
      writeSelfScript: (c) => { written = c; return true; },
    });
    assert.strictEqual(uBadHost.updated, false);
    assert.strictEqual(uBadHost.reason, "missing_or_untrusted_asset");
    assert.strictEqual(written, "");

    // Rejects corrupted HTML payload
    const uBadBody = await mod.checkAndApplySelfUpdate({
      currentVersion: "1.6.6",
      force: true,
      nowMs: () => 2000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      fetchRelease: async () => ({
        tag_name: "v1.7.0",
        assets: [{ name: "XMUM-Attendance-Scriptable.js", browser_download_url: "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.7.0/XMUM-Attendance-Scriptable.js" }],
      }),
      downloadScript: async () => "<html>502 Bad Gateway</html>",
      writeSelfScript: (c) => { written = c; return true; },
    });
    assert.strictEqual(uBadBody.updated, false);
    assert.strictEqual(uBadBody.reason, "invalid_payload");
    assert.strictEqual(written, "");

    // Throttled within 24h unless force=true
    const uThrot = await mod.checkAndApplySelfUpdate({
      currentVersion: "1.6.6",
      force: false,
      nowMs: () => 3000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      fetchRelease: async () => { throw new Error("should not fetch when throttled"); },
    });
    assert.strictEqual(uThrot.updated, false);
    assert.strictEqual(uThrot.reason, "throttled");

    // Valid newer release updates script cleanly
    const uOk = await mod.checkAndApplySelfUpdate({
      currentVersion: "1.6.6",
      force: true,
      nowMs: () => 4000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      fetchRelease: async () => ({
        tag_name: "v1.7.0",
        assets: [{ name: "XMUM-Attendance-Scriptable.js", browser_download_url: "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.7.0/XMUM-Attendance-Scriptable.js" }],
      }),
      downloadScript: async () => fakeCode,
      writeSelfScript: (c) => { written = c; return true; },
    });
    assert.strictEqual(uOk.updated, true);
    assert.strictEqual(uOk.version, "1.7.0");
    assert.strictEqual(written, fakeCode);
    assert.strictEqual(meta.lastUpdatedTo, "1.7.0");
  }

  // 4t. iOS anonymous 24h heartbeat: sends UUID+platform+version once per 24h, re-sends on version bump, respects syncAp=false
  {
    let meta = {};
    const beats = [];
    const hOff = await mod.sendActiveHeartbeat({
      syncAp: false,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      postHeartbeat: async (p) => { beats.push(p); return { ok: true }; },
    });
    assert.strictEqual(hOff.sent, false);
    assert.strictEqual(beats.length, 0);

    const h1 = await mod.sendActiveHeartbeat({
      syncAp: true,
      currentVersion: "1.6.6",
      nowMs: () => 10_000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      postHeartbeat: async (p) => { beats.push(p); return { ok: true }; },
    });
    assert.strictEqual(h1.sent, true);
    assert.strictEqual(beats.length, 1);
    assert.strictEqual(beats[0].platform, "ios");
    assert.strictEqual(beats[0].appVersion, "1.6.6");
    assert.ok(/^[0-9a-f-]{36}$/.test(beats[0].installId));

    const h2 = await mod.sendActiveHeartbeat({
      syncAp: true,
      currentVersion: "1.6.6",
      nowMs: () => 20_000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      postHeartbeat: async (p) => { beats.push(p); return { ok: true }; },
    });
    assert.strictEqual(h2.sent, false);
    assert.strictEqual(h2.reason, "throttled");
    assert.strictEqual(beats.length, 1);

    // Version bump sends immediately with same persistent installId
    const h3 = await mod.sendActiveHeartbeat({
      syncAp: true,
      currentVersion: "1.7.0",
      nowMs: () => 25_000,
      loadMeta: () => meta,
      saveMeta: (m) => { meta = m; },
      postHeartbeat: async (p) => { beats.push(p); return { ok: true }; },
    });
    assert.strictEqual(h3.sent, true);
    assert.strictEqual(beats.length, 2);
    assert.strictEqual(beats[1].installId, beats[0].installId);
    assert.strictEqual(beats[1].appVersion, "1.7.0");
  }

  console.log("IOS_SMART_TESTS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        from xmum_attendance import __version__ as app_ver
        proc = subprocess.run(
            ["node", "-e", js_test, str(ios_js), expected_rsa, app_ver],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("IOS_SMART_TESTS_OK", proc.stdout)

    def test_ios_shortcut_builder_and_signed_artifact(self):
        import importlib.util
        import plistlib

        root = Path(__file__).resolve().parent.parent
        builder_path = root / "mobile" / "ios" / "build_shortcut.py"
        signed_path = root / "mobile" / "ios" / "XMUM-Attendance.shortcut"
        self.assertTrue(builder_path.is_file())
        self.assertTrue(signed_path.is_file())

        # Committed .shortcut artifact must be Apple-signed (AEA1 archive header)
        signed_bytes = signed_path.read_bytes()
        self.assertTrue(signed_bytes.startswith(b"AEA1"), "XMUM-Attendance.shortcut must be signed with `shortcuts sign`")
        self.assertGreater(len(signed_bytes), 2048)

        spec = importlib.util.spec_from_file_location("xmum_ios_build_shortcut", builder_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        wf = mod.build_shortcut_dict()
        actions = wf["WFWorkflowActions"]
        # Fast single-spawn path: starts directly with the 3-pass repeat loop (no Step-0 RunScriptInlineIntent)
        self.assertFalse(
            any(a["WFWorkflowActionIdentifier"] == "dk.simonbs.Scriptable.RunScriptInlineIntent" for a in actions),
            "Main check-in Shortcut must not spawn a second inline Scriptable runtime",
        )
        self.assertEqual(actions[0]["WFWorkflowActionIdentifier"], "is.workflow.actions.repeat.count")
        self.assertEqual(actions[0]["WFWorkflowActionParameters"]["WFRepeatCount"], 3)
        self.assertTrue(
            any(
                a["WFWorkflowActionIdentifier"] == "is.workflow.actions.url"
                and a["WFWorkflowActionParameters"].get("WFURLActionURL") == "scriptable:///run/XMUM%20Attendance"
                for a in actions
            )
        )
        outer_repeat = actions[0]
        self.assertEqual(outer_repeat["WFWorkflowActionParameters"]["WFRepeatCount"], 3)

        # Verify balanced control flow groups (Repeat / If)
        open_groups = []
        for act in actions:
            params = act["WFWorkflowActionParameters"]
            mode = params.get("WFControlFlowMode")
            gid = params.get("GroupingIdentifier")
            if mode == 0:
                open_groups.append(gid)
            elif mode == 1:
                self.assertTrue(open_groups and open_groups[-1] == gid)
            elif mode == 2:
                self.assertEqual(open_groups.pop(), gid)
        self.assertEqual(open_groups, [])

        # Verify Dictionary keys & Scriptable Run Script action
        dict_act = next(a for a in actions if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.dictionary")
        keys = [
            item["WFKey"]["Value"]["string"]
            for item in dict_act["WFWorkflowActionParameters"]["WFItems"]["Value"]["WFDictionaryFieldValueItems"]
        ]
        self.assertEqual(keys, ["attempt", "maxAttempts", "ssid", "bssid", "rssi", "shortcutNotifies", "source"])

        run_act = next(
            a for a in actions if a["WFWorkflowActionIdentifier"] == "dk.simonbs.Scriptable.ParameterizedRunScriptIntent"
        )
        run_params = run_act["WFWorkflowActionParameters"]
        self.assertEqual(run_params["fileName"], "XMUM Attendance")
        self.assertFalse(run_params["ShowWhenRun"])
        self.assertFalse(run_params["runInApp"])
        self.assertEqual(
            run_params["parameter"]["Value"]["OutputUUID"],
            dict_act["WFWorkflowActionParameters"]["UUID"],
        )

        # Every conditional comparing text must read from `detect.text` (WFStringContentItem), never raw untyped outputs
        detect_uuids = {
            a["WFWorkflowActionParameters"]["UUID"]
            for a in actions
            if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.detect.text"
        }
        self.assertEqual(len(detect_uuids), 3)
        cond_starts = [
            a["WFWorkflowActionParameters"]
            for a in actions
            if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.conditional"
            and a["WFWorkflowActionParameters"].get("WFControlFlowMode") == 0
        ]
        self.assertEqual(len(cond_starts), 4)
        self.assertIn("NEED_LOGIN", {cp["WFConditionalActionString"] for cp in cond_starts})
        for cp in cond_starts:
            self.assertIn(cp["WFInput"]["Variable"]["Value"]["OutputUUID"], detect_uuids)
            self.assertIn(cp["WFCondition"], (99, 999))
            self.assertTrue(cp["WFConditionalActionString"])

        self.assertTrue(any(a["WFWorkflowActionIdentifier"] == "is.workflow.actions.notification" for a in actions))
        self.assertTrue(any(a["WFWorkflowActionIdentifier"] == "is.workflow.actions.returntohomescreen" for a in actions))

        wifi_sets = [
            a["WFWorkflowActionParameters"]
            for a in actions
            if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.wifi.set"
        ]
        self.assertEqual([w["OnValue"] for w in wifi_sets], [0, 1])
        self.assertTrue(all(type(w["OnValue"]) is int for w in wifi_sets))

        # Verify unsigned binary plist round-trips cleanly
        with tempfile.TemporaryDirectory() as tmp:
            out_p = Path(tmp) / "test.shortcut"
            mod.write_shortcut(out_p, sign=False)
            loaded = plistlib.loads(out_p.read_bytes())
            self.assertEqual(len(loaded["WFWorkflowActions"]), len(actions))

            # Verify 1-tap Setup Shortcut (signed artifact + inline Scriptable installer)
            setup_signed_path = root / "mobile" / "ios" / "XMUM-Attendance-Setup.shortcut"
            self.assertTrue(setup_signed_path.is_file())
            setup_bytes = setup_signed_path.read_bytes()
            self.assertTrue(setup_bytes.startswith(b"AEA1"), "XMUM-Attendance-Setup.shortcut must be signed with `shortcuts sign`")
            self.assertGreater(len(setup_bytes), 2048)

            setup_wf = mod.build_setup_shortcut_dict()
            setup_acts = setup_wf["WFWorkflowActions"]
            self.assertEqual(len(setup_acts), 1)
            self.assertEqual(setup_acts[0]["WFWorkflowActionIdentifier"], "dk.simonbs.Scriptable.RunScriptInlineIntent")
            setup_params = setup_acts[0]["WFWorkflowActionParameters"]
            self.assertTrue(setup_params["runInApp"])
            self.assertIn("XMUM Attendance.js", setup_params["script"])
            self.assertIn("xmum_att_user", setup_params["script"])
            self.assertIn("https://xmum-att.vercel.app/dl/XMUM%20Attendance.shortcut", setup_params["script"])

            out_setup = Path(tmp) / "test-setup.shortcut"
            mod.write_shortcut(out_setup, sign=False, workflow_dict=setup_wf)
            loaded_setup = plistlib.loads(out_setup.read_bytes())
            self.assertEqual(len(loaded_setup["WFWorkflowActions"]), 1)

    def test_download_site_and_native_android_version_parity(self):
        from xmum_attendance import __version__ as app_ver

        root = Path(__file__).resolve().parent.parent
        html_path = root / "docs" / "index.html"
        icon_path = root / "docs" / "icon.png"
        self.assertTrue(html_path.is_file())
        self.assertTrue(icon_path.is_file())

        html = html_path.read_text(encoding="utf-8")
        for expected_asset in (
            "XMUM-Attendance-Windows.exe",
            "XMUM-Attendance-macOS.dmg",
            "XMUM-Attendance-Android.apk",
            "XMUM%20Attendance.shortcut",
            "XMUM%20Attendance.mobileconfig",
            "xmum-att.vercel.app/run",
            "icons/apple.svg",
            "icons/ios.svg",
            "icons/android.svg",
            "icons/windows.svg",
            "btn-dl-ic",
            "mac-dot--close",
            "win-controls",
            "win-btn--close",
        ):
            self.assertIn(expected_asset, html)

        for web_shortcut in (
            root / "docs" / "dl" / "XMUM Attendance.shortcut",
            root / "docs" / "dl" / "Install XMUM Attendance.shortcut",
        ):
            self.assertTrue(web_shortcut.is_file())
            self.assertTrue(web_shortcut.read_bytes().startswith(b"AEA1"))

        import plistlib, struct
        clip_path = root / "docs" / "dl" / "XMUM Attendance.mobileconfig"
        self.assertTrue(clip_path.is_file())
        clip = plistlib.loads(clip_path.read_bytes())
        wc = clip["PayloadContent"][0]
        self.assertEqual(wc["Label"], "Attendance")
        self.assertEqual(wc["URL"], "https://xmum-att.vercel.app/run")
        self.assertTrue(wc["FullScreen"])
        self.assertTrue(wc["Precomposed"])
        self.assertTrue(wc["IsRemovable"])
        self.assertTrue(isinstance(wc["Icon"], bytes) and wc["Icon"].startswith(b"\x89PNG"))
        # Must be opaque RGB (color_type=2) with no alpha channel so iOS Home Screen never draws black borders
        _, _, _, color_type = struct.unpack(">IIBB", wc["Icon"][16:26])
        self.assertEqual(color_type, 2)
        self.assertTrue((root / "docs" / "run.html").is_file())
        self.assertTrue((root / "docs" / "apple-touch-icon.png").is_file())

        gradle_path = root / "mobile" / "android" / "xmum-app" / "app" / "build.gradle.kts"
        self.assertTrue(gradle_path.is_file())
        gradle_text = gradle_path.read_text(encoding="utf-8")
        self.assertIn(f'val appVersionName = "{app_ver}"', gradle_text)

    def test_desktop_multipass_wifi_refresh_and_ap_recheck(self):
        from xmum_attendance.app import _run_checkin_with_ap_refresh
        from xmum_attendance.room_ap import load_local_ap_cache

        open_cls = [{
            "courseCode": "MAT315",
            "courseName": "Time Series",
            "roomName": "A2#G11",
            "roomNumber": "211",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s1",
            "attendanceStatus": "0",
        }]
        signed_cls = [dict(open_cls[0], attendanceStatus="1")]

        # 1. check_room_ap_match caches remote VPS APs locally even on mismatch (different_ap)
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "aps.json"
            fetches = []

            def fake_fetch(url, timeout):
                fetches.append(url)
                return 200, json.dumps({"aps": [{"bssid": "aa:bb:cc:dd:ee:11", "ssid": "Student-5G", "seenCount": 3}]}).encode()

            r_diff = check_room_ap_match(
                "A2#G11",
                {"bssid": "aa:bb:cc:dd:ee:99", "redacted": False},
                sync_enabled=True,
                cache_path=cp,
                platform="darwin",
                fetch_fn=fake_fetch,
            )
            self.assertEqual(r_diff["status"], "different_ap")
            self.assertEqual(len(fetches), 1)
            cached = load_local_ap_cache(cache_path=cp, platform="darwin")
            self.assertEqual(cached["A2#G11"][0]["bssid"], "aa:bb:cc:dd:ee:11")

            # Subsequent match hits local cache without hitting VPS again
            r_hit = check_room_ap_match(
                "A2#G11",
                {"bssid": "aa:bb:cc:dd:ee:11", "redacted": False},
                sync_enabled=True,
                cache_path=cp,
                platform="darwin",
                fetch_fn=fake_fetch,
            )
            self.assertEqual(r_hit["status"], "matched")
            self.assertEqual(len(fetches), 1)

        # 2. Windows sticky corridor AP: Refresh 1 stays different_ap (skips submit), Refresh 2 matches -> signs in!
        wifi_calls = []
        ap_checks = []
        submits = []

        def fake_wifi_win(force_refresh=False):
            wifi_calls.append(force_refresh)
            if not force_refresh:
                return {"already_on_campus": True, "on_campus": True}
            return {"switched": True, "refreshed": True, "ssid": "Student-5G", "on_campus": True}

        def fake_ap_win(room, sync_enabled=True):
            ap_checks.append((room, sync_enabled))
            # Call 1 (from should_skip_wifi_refresh) -> different_ap
            # Call 2 (recheck after Refresh 1) -> still different_ap (skips doomed submit!)
            # Call 3 (recheck after Refresh 2) -> matched!
            if len(ap_checks) <= 2:
                return {"status": "different_ap", "bssid": "aa:bb:cc:dd:ee:99", "message": "Different AP"}
            return {"status": "matched", "bssid": "aa:bb:cc:dd:ee:11", "message": "Matched"}

        def fake_checkin_win(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            submits.append(kw)
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 1}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_win),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", side_effect=lambda cls, sync_enabled=True, check_ap_fn=None: (check_ap_fn(cls[0]["roomName"], sync_enabled=sync_enabled)["status"] == "matched", "")),
            mock.patch("xmum_attendance.app.check_room_ap_match", side_effect=fake_ap_win),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_win),
        ):
            outcome, _ = _run_checkin_with_ap_refresh(
                "CST2309001", "pw", do_refresh=True, sync_on=True, max_refresh_attempts=3, retry_pause_sec=0.0,
            )
        self.assertEqual(outcome["status"], "signed_in")
        self.assertEqual(wifi_calls, [False, True, True])
        self.assertEqual(len(submits), 1)  # Did NOT waste a submit on Refresh 1 when AP was still different_ap

        # 3. macOS redacted BSSID: Refresh 1 rejected by portal -> auto Refresh 2 succeeds!
        mac_refreshes = []
        mac_submits = []

        def fake_checkin_mac(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            mac_submits.append(1)
            if len(mac_submits) == 1:
                return {"status": "failed", "message": "Not in classroom range", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 1}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda force_refresh=False: (mac_refreshes.append(force_refresh) or ({"already_on_campus": True, "on_campus": True} if not force_refresh else {"switched": True, "refreshed": True, "ssid": "Student", "on_campus": True}))),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(False, "")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "redacted", "message": "macOS hides BSSID"}),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_mac),
        ):
            out_mac, _ = _run_checkin_with_ap_refresh(
                "CST2309001", "pw", do_refresh=True, sync_on=True, max_refresh_attempts=3, retry_pause_sec=0.0,
            )
        self.assertEqual(out_mac["status"], "signed_in")
        self.assertEqual(mac_refreshes, [False, True, True])
        self.assertEqual(len(mac_submits), 2)

        # 4. PIN error stops immediately on Refresh 1 without extra Wi-Fi cycles
        pin_refreshes = []
        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda force_refresh=False: (pin_refreshes.append(force_refresh) or ({"already_on_campus": True, "on_campus": True} if not force_refresh else {"switched": True, "refreshed": True, "ssid": "Student", "on_campus": True}))),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(False, "")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "unknown"}),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=lambda **kw: {"status": "status_only", "classes": open_cls} if kw.get("status_only") else {"status": "failed", "message": "Invalid PIN code", "classes": open_cls}),
        ):
            out_pin, _ = _run_checkin_with_ap_refresh(
                "CST2309001", "pw", do_refresh=True, sync_on=True, max_refresh_attempts=3, retry_pause_sec=0.0,
            )
        self.assertEqual(out_pin["status"], "failed")
        self.assertEqual(pin_refreshes, [False, True])

        # 5. Final pass still on different_ap enriches failure message with mismatched BSSID + room
        fail_refreshes = []
        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda force_refresh=False: (fail_refreshes.append(force_refresh) or ({"already_on_campus": True, "on_campus": True} if not force_refresh else {"switched": True, "refreshed": True, "ssid": "Student-5G", "on_campus": True}))),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(False, "")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "different_ap", "bssid": "aa:bb:cc:dd:ee:99"}),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=lambda **kw: {"status": "status_only", "classes": open_cls} if kw.get("status_only") else {"status": "failed", "message": "Not in range", "classes": open_cls}),
        ):
            out_fail, _ = _run_checkin_with_ap_refresh(
                "CST2309001", "pw", do_refresh=True, sync_on=True, max_refresh_attempts=3, retry_pause_sec=0.0,
            )
        self.assertEqual(out_fail["status"], "failed")
        self.assertEqual(fail_refreshes, [False, True, True, True])
        self.assertIn("aa:bb:cc:dd:ee:99", out_fail["message"])
        self.assertIn("A2#G11", out_fail["message"])

        # 6. Hard off-campus switch failure (at home) stops after 1 attempt without hanging
        home_refreshes = []
        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda force_refresh=False: (home_refreshes.append(force_refresh) or {"switched": False, "on_campus": False, "error": "Could not connect to Student"})),
            mock.patch("xmum_attendance.app._checkin_with_retry", return_value={"status": "failed", "message": "Not on campus", "classes": open_cls}),
        ):
            out_home, _ = _run_checkin_with_ap_refresh(
                "CST2309001", "pw", do_refresh=True, sync_on=True, max_refresh_attempts=3, retry_pause_sec=0.0,
            )
        self.assertEqual(out_home["status"], "failed")
        self.assertEqual(home_refreshes, [False, True])

    def test_private_ap_hud_gate_and_live_telemetry(self):
        from xmum_attendance.room_ap import (
            get_live_wifi_telemetry,
            is_ap_hud_enabled,
            record_local_room_ap,
            rssi_dbm_to_signal_pct,
        )

        self.assertEqual(rssi_dbm_to_signal_pct(-50), 100)
        self.assertEqual(rssi_dbm_to_signal_pct(-65), 70)
        self.assertIsNone(rssi_dbm_to_signal_pct(0))

        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / "ap_hud"
            cp = Path(tmp) / "aps.json"

            # Off by default for all users
            self.assertFalse(is_ap_hud_enabled(env={}, flag_path=flag))
            self.assertTrue(is_ap_hud_enabled(cli_flag=True, env={}, flag_path=flag))
            self.assertTrue(is_ap_hud_enabled(env={"XMUM_AP_HUD": "1"}, flag_path=flag))
            flag.write_text("1", encoding="utf-8")
            self.assertTrue(is_ap_hud_enabled(env={}, flag_path=flag))
            self.assertFalse(is_ap_hud_enabled(env={"XMUM_AP_HUD": "0"}, flag_path=flag))

            record_local_room_ap("A2#G11", "aa:bb:cc:dd:ee:11", ssid="Student-5G", band="5 GHz", cache_path=cp, platform="darwin")

            snap_safe = get_live_wifi_telemetry(
                "A2#G11",
                sync_enabled=False,
                wifi_info={"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:11", "band": "5 GHz", "channel": 124, "rssi_dbm": -54, "tx_mbps": 573, "redacted": False},
                ip_addr="10.72.213.240",
                cache_path=cp,
                platform="darwin",
            )
            self.assertEqual(snap_safe["kind"], "safe")
            self.assertIn("SAFE · A2#G11", snap_safe["headline"])
            self.assertIn("92% (-54 dBm)", snap_safe["headline"])
            self.assertIn("aa:bb:cc:dd:ee:11", snap_safe["detail"])

            snap_wrong = get_live_wifi_telemetry(
                "A2#G11",
                sync_enabled=False,
                wifi_info={"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:99", "band": "5 GHz", "rssi_dbm": -68, "redacted": False},
                ip_addr="10.72.213.240",
                cache_path=cp,
                platform="darwin",
            )
            self.assertEqual(snap_wrong["kind"], "warn")
            self.assertIn("WRONG AP · A2#G11", snap_wrong["headline"])

            snap_red = get_live_wifi_telemetry(
                "A2#G11",
                sync_enabled=False,
                wifi_info={"ssid": "", "bssid": "", "band": "5 GHz", "channel": 124, "rssi_dbm": -46, "tx_mbps": 573, "redacted": True},
                ip_addr="10.72.213.240",
                cache_path=cp,
                platform="darwin",
            )
            self.assertEqual(snap_red["kind"], "neutral")
            self.assertTrue(snap_red["redacted"])
            self.assertIn("100% (-46 dBm)", snap_red["headline"])
            self.assertIn("BSSID hidden by macOS", snap_red["detail"])

            snap_off = get_live_wifi_telemetry(
                "A2#G11",
                sync_enabled=False,
                wifi_info={"ssid": "HomeWiFi", "bssid": "aa:bb:cc:dd:ee:11", "band": "5 GHz", "rssi_dbm": -61, "redacted": False},
                ip_addr="192.168.1.42",
                cache_path=cp,
                platform="darwin",
            )
            self.assertEqual(snap_off["kind"], "danger")
            self.assertIn("OFF CAMPUS", snap_off["headline"])

    def test_active_install_heartbeat_server_and_client_throttling(self):
        import datetime as _dt
        from xmum_attendance import __version__ as app_ver
        from xmum_attendance.room_ap import send_active_heartbeat

        # Verify Android script version matches package __version__
        android_src = (Path(__file__).resolve().parent.parent / "mobile" / "android" / "android_checkin.py").read_text(encoding="utf-8")
        self.assertIn(f'APP_VERSION = "{app_ver}"', android_src)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rooms.db"
            state_path = Path(tmp) / "install.json"

            srv = create_server(host="127.0.0.1", port=0, db_path=db_path)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                # 1. Seed older records directly via store to verify 24h / 7d / 30d windows
                now_utc = _dt.datetime.now(_dt.timezone.utc)
                srv.store.heartbeat("11111111-1111-4111-8111-111111111111", "ios", "1.6.6", now=now_utc - _dt.timedelta(days=3))
                srv.store.heartbeat("22222222-2222-4222-8222-222222222222", "windows", "1.6.5", now=now_utc - _dt.timedelta(days=15))
                srv.store.heartbeat("33333333-3333-4333-8333-333333333333", "android", "1.6.2", now=now_utc - _dt.timedelta(days=45))

                # 2. Live HTTP POST via Desktop client (sends once, throttles repeat, re-sends on version bump)
                r_off = send_active_heartbeat(sync_enabled=False, registry_url=base_url, state_path=state_path, platform="darwin")
                self.assertFalse(r_off["sent"])

                clock = {"t": 1_700_000_000.0}
                r1 = send_active_heartbeat(
                    sync_enabled=True,
                    app_version="1.6.6",
                    registry_url=base_url,
                    state_path=state_path,
                    platform="darwin",
                    now_fn=lambda: clock["t"],
                )
                self.assertTrue(r1["sent"])
                self.assertEqual(r1["platform"], "macos")

                clock["t"] += 3600.0
                r2 = send_active_heartbeat(
                    sync_enabled=True,
                    app_version="1.6.6",
                    registry_url=base_url,
                    state_path=state_path,
                    platform="darwin",
                    now_fn=lambda: clock["t"],
                )
                self.assertFalse(r2["sent"])
                self.assertEqual(r2["reason"], "throttled")

                r3 = send_active_heartbeat(
                    sync_enabled=True,
                    app_version="1.7.0",
                    registry_url=base_url,
                    state_path=state_path,
                    platform="darwin",
                    now_fn=lambda: clock["t"],
                )
                self.assertTrue(r3["sent"])
                self.assertEqual(r3["installId"], r1["installId"])

                # 3. Server strictly rejects Student IDs or invalid platforms (HTTP 400)
                for bad_payload in (
                    {"installId": "CST2309001", "platform": "macos", "appVersion": "1.6.6"},
                    {"installId": "44444444-4444-4444-8444-444444444444", "platform": "fridge", "appVersion": "1.6.6"},
                ):
                    req = urllib.request.Request(
                        f"{base_url}/api/v1/heartbeat",
                        data=json.dumps(bad_payload).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req)
                    self.assertEqual(ctx.exception.code, 400)
                    ctx.exception.close()

                # 4. GET /api/v1/stats reports accurate DAU/WAU/MAU + platform & version breakdown
                with urllib.request.urlopen(f"{base_url}/api/v1/stats") as resp:
                    st = json.loads(resp.read().decode())
                self.assertTrue(st["ok"])
                u = st["users"]
                self.assertEqual(u["total"], 4)
                self.assertEqual(u["active24h"], 1)
                self.assertEqual(u["active7d"], 2)
                self.assertEqual(u["active30d"], 3)
                self.assertEqual(u["byPlatform"], {"android": 1, "ios": 1, "macos": 1, "windows": 1})
                self.assertEqual(u["active7dByPlatform"], {"ios": 1, "macos": 1})
                self.assertEqual(u["byVersion"]["1.7.0"], 1)
            finally:
                srv.shutdown()
                srv.store.close()
                srv.server_close()

    def test_android_ap_sync_query_guard_and_self_updater(self):
        import importlib.util

        root = Path(__file__).resolve().parent.parent
        android_path = root / "mobile" / "android" / "android_checkin.py"
        spec = importlib.util.spec_from_file_location("xmum_android_checkin", android_path)
        amod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(amod)

        # 1. Termux Wi-Fi JSON parsing (normal 5GHz, 2.4GHz, redacted 02:00:00:00:00:00)
        w5 = amod.parse_termux_wifi_info(json.dumps({
            "ssid": '"Student-5G"',
            "bssid": "AA:BB:CC:DD:EE:11",
            "rssi": -58,
            "frequency_mhz": 5220,
        }))
        self.assertEqual(w5["ssid"], "Student-5G")
        self.assertEqual(w5["bssid"], "aa:bb:cc:dd:ee:11")
        self.assertEqual(w5["band"], "5 GHz")
        self.assertEqual(w5["signal_pct"], 84)
        self.assertFalse(w5["redacted"])

        w_red = amod.parse_termux_wifi_info(json.dumps({
            "ssid": "<unknown ssid>",
            "bssid": "02:00:00:00:00:00",
            "rssi": -60,
            "frequency_mhz": 2437,
        }))
        self.assertEqual(w_red["ssid"], "")
        self.assertEqual(w_red["bssid"], "")
        self.assertEqual(w_red["band"], "2.4 GHz")
        self.assertTrue(w_red["redacted"])

        # 2. query/opt bad-payload guard
        self.assertEqual(amod.parse_query_classes_response({"meta": {"success": True, "statusCode": 200}, "data": {"records": [{"a": 1}]}}), [{"a": 1}])
        with self.assertRaises(RuntimeError):
            amod.parse_query_classes_response({"meta": {"success": False, "message": "expired"}, "data": False})
        with self.assertRaises(RuntimeError):
            amod.parse_query_classes_response({"meta": {"success": True}, "data": None})

        # 3. Live VPS Room-AP sync + matching + self-updater
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "rooms.db"
            ap_cache = Path(tmp) / "aps.json"
            state_path = Path(tmp) / "install.json"
            fake_script = Path(tmp) / "android_checkin.py"
            fake_script.write_text("#!/usr/bin/env python3\n# old\n", encoding="utf-8")

            srv = create_server(host="127.0.0.1", port=0, db_path=db_path)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                # Weak signal ignored
                weak = amod.report_verified_room_ap("A2#G11", {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:77", "signal_pct": 40}, registry_url=base_url, cache_path=ap_cache)
                self.assertFalse(weak["recorded_local"])
                self.assertEqual(weak["reason"], "weak_signal")

                # Strong signal syncs to live VPS and caches locally
                rep = amod.report_verified_room_ap("A2#G11", w5, registry_url=base_url, cache_path=ap_cache)
                self.assertTrue(rep["recorded_local"])
                self.assertTrue(rep["synced"])

                # Matching vs different AP vs off-campus
                m_ok = amod.check_room_ap_match("A2#G11", w5, registry_url=base_url, cache_path=ap_cache)
                self.assertEqual(m_ok["status"], "matched")
                m_diff = amod.check_room_ap_match("A2#G11", {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:99"}, registry_url=base_url, cache_path=ap_cache)
                self.assertEqual(m_diff["status"], "different_ap")
                m_off = amod.check_room_ap_match("A2#G11", {"ssid": "HomeWiFi", "bssid": "aa:bb:cc:dd:ee:11"}, registry_url=base_url, cache_path=ap_cache)
                self.assertEqual(m_off["status"], "off_campus")
            finally:
                srv.shutdown()
                srv.store.close()
                srv.server_close()

            # Self-updater: rejects untrusted host, rejects corrupt body, throttles 24h, updates atomically
            good_payload = (
                "#!/usr/bin/env python3\n"
                "APP_VERSION = '1.7.0'\n"
                "def encrypt_cas_password(p): return p\n"
                "def main(): return 0\n"
                + ("#x\n" * 1500)
                + 'if __name__ == "__main__":\n    main()\n'
            )

            bad_host = amod.check_and_apply_self_update(
                current_version="1.6.6",
                force=True,
                state_path=state_path,
                script_path=fake_script,
                fetch_release_fn=lambda _u, _t: (200, json.dumps({"tag_name": "v1.7.0", "assets": [{"name": "android_checkin.py", "browser_download_url": "https://evil.example.com/a.py"}]}).encode()),
                download_fn=lambda _u, _t: good_payload,
                now_fn=lambda: 1000.0,
            )
            self.assertFalse(bad_host["updated"])
            self.assertEqual(bad_host["reason"], "missing_or_untrusted_asset")

            bad_body = amod.check_and_apply_self_update(
                current_version="1.6.6",
                force=True,
                state_path=state_path,
                script_path=fake_script,
                fetch_release_fn=lambda _u, _t: (200, json.dumps({"tag_name": "v1.7.0", "assets": [{"name": "android_checkin.py", "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.7.0/android_checkin.py"}]}).encode()),
                download_fn=lambda _u, _t: "<html>502</html>",
                now_fn=lambda: 1100.0,
            )
            self.assertFalse(bad_body["updated"])
            self.assertEqual(bad_body["reason"], "invalid_payload")

            throt = amod.check_and_apply_self_update(
                current_version="1.6.6",
                force=False,
                state_path=state_path,
                script_path=fake_script,
                fetch_release_fn=lambda _u, _t: (_ for _ in ()).throw(AssertionError("should be throttled")),
                now_fn=lambda: 1200.0,
            )
            self.assertEqual(throt["reason"], "throttled")

            ok_upd = amod.check_and_apply_self_update(
                current_version="1.6.6",
                force=True,
                state_path=state_path,
                script_path=fake_script,
                fetch_release_fn=lambda _u, _t: (200, json.dumps({"tag_name": "v1.7.0", "assets": [{"name": "android_checkin.py", "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.7.0/android_checkin.py"}]}).encode()),
                download_fn=lambda _u, _t: good_payload,
                now_fn=lambda: 1300.0,
            )
            self.assertTrue(ok_upd["updated"])
            self.assertEqual(ok_upd["version"], "1.7.0")
            self.assertEqual(fake_script.read_text(encoding="utf-8"), good_payload)

    def test_targeted_room_bssid_windows_macos_and_checkin_loop(self):
        import ctypes
        from xmum_attendance.app import _run_checkin_with_ap_refresh
        from xmum_attendance.room_ap import get_known_room_bssids, record_local_room_ap
        from xmum_attendance.wifi import (
            _connect_windows_bssid,
            build_windows_bssid_list,
            normalize_bssid_str,
            parse_bssid_bytes,
            parse_windows_bssid_scan,
            select_best_visible_room_ap,
        )

        # 1. BSSID byte parsing & normalization
        self.assertEqual(parse_bssid_bytes("AA-BB-CC-DD-EE-11"), bytes.fromhex("aabbccddee11"))
        self.assertEqual(normalize_bssid_str("AA:BB:CC:DD:EE:11"), "aa:bb:cc:dd:ee:11")
        self.assertIsNone(parse_bssid_bytes("00:00:00:00:00:00"))
        self.assertIsNone(parse_bssid_bytes("ff:ff:ff:ff:ff:ff"))
        self.assertIsNone(parse_bssid_bytes("<redacted>"))
        self.assertIsNone(parse_bssid_bytes("invalid"))

        # 2. Locale-agnostic Windows BSSID scan parsing (English + Chinese)
        win_scan_out = (
            "Interface name : Wi-Fi\n"
            "There are 3 networks currently visible.\n\n"
            "SSID 1 : Student-5G\n"
            "    Network type            : Infrastructure\n"
            "    BSSID 1                 : aa:bb:cc:dd:ee:99\n"
            "         Signal             : 95%\n"
            "         Channel            : 36\n"
            "    BSSID 2                 : AA:BB:CC:DD:EE:11\n"
            "         信号               : 58%\n"
            "         Channel            : 149\n\n"
            "SSID 2 : Student\n"
            "    BSSID 1                 : aa:bb:cc:dd:ee:12\n"
            "         Signal             : 76%\n\n"
            "SSID 3 : Student@APU\n"
            "    BSSID 1                 : aa:bb:cc:dd:ee:11\n"
            "         Signal             : 99%\n"
        )
        parsed = parse_windows_bssid_scan(win_scan_out)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:99", "signal_pct": 95})
        self.assertEqual(parsed[1], {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:11", "signal_pct": 58})
        self.assertEqual(parsed[2], {"ssid": "Student", "bssid": "aa:bb:cc:dd:ee:12", "signal_pct": 76})

        # 3. Classroom AP selection: ignores stronger corridor AP, prefers stronger wall penetration, enforces floor
        picked = select_best_visible_room_ap(parsed, ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"])
        self.assertEqual([p["bssid"] for p in picked], ["aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:11"])

        # Near-tie prefers 5 GHz (Student-5G +3 dB tie-break) and keeps ultra-weak signals (>= -120 dBm / >= 1%)
        near_tie = select_best_visible_room_ap(
            [
                {"ssid": "Student", "bssid": "aa:bb:cc:dd:ee:12", "rssi_dbm": -66},
                {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:11", "rssi_dbm": -68},
                {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:13", "rssi_dbm": -96},  # very weak, still tried
            ],
            ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:13"],
        )
        self.assertEqual(
            [p["bssid"] for p in near_tie],
            ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12", "aa:bb:cc:dd:ee:13"],
        )

        # Even 1% Windows signal is tried (while 0% is ignored)
        weak_win = select_best_visible_room_ap(
            [
                {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:14", "signal_pct": 1},
                {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:15", "signal_pct": 0},
            ],
            ["aa:bb:cc:dd:ee:14", "aa:bb:cc:dd:ee:15"],
        )
        self.assertEqual([p["bssid"] for p in weak_win], ["aa:bb:cc:dd:ee:14"])

        # Very weak 1% classroom AP uses fast 8s timeout cap so fallback stays snappy
        weak_scan_out = (
            "SSID 1 : Student-5G\n"
            "    BSSID 1 : aa:bb:cc:dd:ee:14\n"
            "         Signal : 1%\n"
        )
        weak_waits = []
        with mock.patch(
            "xmum_attendance.wifi._wait_for_campus_network",
            side_effect=lambda **kw: (weak_waits.append(kw["timeout"]) or (True, "10.68.102.2", False)),
        ):
            res_weak_1pct = _connect_windows_bssid(
                target_bssids=["aa:bb:cc:dd:ee:14"],
                saved_profiles=["Student-5G"],
                candidates=["Student-5G", "Student"],
                timeout=18.0,
                lookup_fn=lambda _: "10.68.102.2",
                run_fn=lambda cmd: (0, weak_scan_out, ""),
                sleep_fn=lambda _: None,
                wlan_connect_fn=lambda prof, mac, sleep_fn=None: (True, ""),
            )
        self.assertTrue(res_weak_1pct["targeted"])
        self.assertEqual(res_weak_1pct["targeted_bssid"], "aa:bb:cc:dd:ee:14")
        self.assertEqual(weak_waits, [8.0])

        # 4. Win32 DOT11_BSSID_LIST binary layout verification (cross-platform)
        b_one = build_windows_bssid_list(["aa:bb:cc:dd:ee:11"])
        self.assertIsNotNone(b_one)
        self.assertEqual(b_one.Header.Type, 0x80)
        self.assertEqual(b_one.Header.Revision, 1)
        self.assertEqual(b_one.Header.Size, ctypes.sizeof(b_one))
        self.assertEqual(ctypes.sizeof(b_one), 20)
        self.assertEqual(b_one.uNumOfEntries, 1)
        self.assertEqual(b_one.uTotalNumOfEntries, 1)
        self.assertEqual(bytes(b_one.BSSIDs[0]), bytes.fromhex("aabbccddee11"))

        b_two = build_windows_bssid_list(["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"])
        self.assertIsNotNone(b_two)
        self.assertEqual(ctypes.sizeof(b_two), 24)
        self.assertEqual(b_two.Header.Size, 24)
        self.assertEqual(b_two.uNumOfEntries, 2)
        self.assertEqual(bytes(b_two.BSSIDs[1]), bytes.fromhex("aabbccddee12"))
        self.assertIsNone(build_windows_bssid_list(["00:00:00:00:00:00"]))

        # 5. _connect_windows_bssid locks directly onto classroom BSSID despite stronger corridor AP
        wlan_calls = []
        win_targeted = _connect_windows_bssid(
            target_bssids=["aa:bb:cc:dd:ee:11"],
            saved_profiles=["HomeWiFi", "Student-5G", "Student"],
            candidates=["Student-5G", "Student"],
            timeout=5.0,
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (0, win_scan_out, ""),
            sleep_fn=lambda _: None,
            wlan_connect_fn=lambda prof, mac, sleep_fn=None: (wlan_calls.append((prof, mac)) or (True, "")),
        )
        self.assertTrue(win_targeted["targeted"])
        self.assertTrue(win_targeted["on_campus"])
        self.assertEqual(win_targeted["targeted_bssid"], "aa:bb:cc:dd:ee:11")
        self.assertEqual(win_targeted["ssid"], "Student-5G")
        self.assertEqual(wlan_calls, [("Student-5G", "aa:bb:cc:dd:ee:11")])

        # When classroom BSSID is out of scan radius, does not invoke wlanapi at all
        wlan_calls_miss = []
        win_miss = _connect_windows_bssid(
            target_bssids=["aa:bb:cc:dd:ee:77"],
            saved_profiles=["Student-5G"],
            candidates=["Student-5G", "Student"],
            timeout=5.0,
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (0, win_scan_out, ""),
            sleep_fn=lambda _: None,
            wlan_connect_fn=lambda prof, mac, sleep_fn=None: (wlan_calls_miss.append((prof, mac)) or (True, "")),
        )
        self.assertFalse(win_miss["targeted"])
        self.assertEqual(win_miss["reason"], "no_room_ap_visible")
        self.assertEqual(wlan_calls_miss, [])

        # Stale Windows scan cache triggers active WlanScan and finds classroom AP on second read
        scan_reads = iter([
            "SSID 1 : Student-5G\n    BSSID 1 : aa:bb:cc:dd:ee:99\n         Signal : 95%\n",
            win_scan_out,
        ])
        rescan_triggered = []
        wlan_calls_rescan = []
        win_rescanned = _connect_windows_bssid(
            target_bssids=["aa:bb:cc:dd:ee:11"],
            saved_profiles=["Student-5G"],
            candidates=["Student-5G", "Student"],
            timeout=5.0,
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (0, next(scan_reads), ""),
            sleep_fn=lambda _: None,
            wlan_scan_fn=lambda sleep_fn=None: (rescan_triggered.append(1) or True),
            wlan_connect_fn=lambda prof, mac, sleep_fn=None: (wlan_calls_rescan.append((prof, mac)) or (True, "")),
        )
        self.assertTrue(win_rescanned["targeted"])
        self.assertEqual(rescan_triggered, [1])
        self.assertEqual(wlan_calls_rescan, [("Student-5G", "aa:bb:cc:dd:ee:11")])

        # 6. ensure_campus_wifi uses targeted BSSID first & falls back cleanly on Windows & macOS
        win_cmds = []
        res_win_ok = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (win_cmds.append(cmd) or (0, "    All User Profile     : Student-5G\n", "")),
            sleep_fn=lambda _: None,
            platform="win32",
            force_refresh=True,
            target_bssids=["aa:bb:cc:dd:ee:11"],
            targeted_connect_fn=lambda **kw: {
                "targeted": True,
                "switched": True,
                "refreshed": True,
                "targeted_bssid": kw["target_bssids"][0],
                "ssid": "Student-5G",
                "on_campus": True,
                "address": "10.68.102.2",
            },
        )
        self.assertTrue(res_win_ok["on_campus"])
        self.assertEqual(res_win_ok["targeted_bssid"], "aa:bb:cc:dd:ee:11")
        self.assertNotIn(["netsh", "wlan", "disconnect"], win_cmds)

        # Windows fallback when targeted connect fails
        win_fb_cmds = []
        res_win_fb = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (win_fb_cmds.append(cmd) or (0, "    All User Profile     : Student-5G\n", "")),
            sleep_fn=lambda _: None,
            platform="win32",
            force_refresh=True,
            target_bssids=["aa:bb:cc:dd:ee:11"],
            targeted_connect_fn=lambda **kw: {"targeted": False, "reason": "no_room_ap_visible"},
        )
        self.assertTrue(res_win_fb["on_campus"])
        self.assertNotIn("targeted_bssid", res_win_fb)
        self.assertIn(["netsh", "wlan", "disconnect"], win_fb_cmds)
        self.assertIn(["netsh", "wlan", "connect", "name=Student-5G"], win_fb_cmds)

        # macOS targeted success skips blind power-cycle and receives credentials
        mac_cmds = []
        mac_target_kwargs = {}

        def fake_mac_run(cmd):
            mac_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tStudent-5G\n", ""
            return 0, "", ""

        res_mac_ok = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=fake_mac_run,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
            target_bssids=["aa:bb:cc:dd:ee:11"],
            wifi_username="CST2309001",
            wifi_password="pw",
            targeted_connect_fn=lambda **kw: (
                mac_target_kwargs.update(kw)
                or {
                    "targeted": True,
                    "switched": True,
                    "refreshed": True,
                    "targeted_bssid": "aa:bb:cc:dd:ee:11",
                    "ssid": "Student-5G",
                    "on_campus": True,
                    "address": "10.68.102.2",
                }
            ),
        )
        self.assertTrue(res_mac_ok["on_campus"])
        self.assertEqual(res_mac_ok["targeted_bssid"], "aa:bb:cc:dd:ee:11")
        self.assertEqual(mac_target_kwargs["wifi_username"], "CST2309001")
        self.assertEqual(mac_target_kwargs["wifi_password"], "pw")
        self.assertNotIn(["networksetup", "-setairportpower", "en0", "off"], mac_cmds)

        # macOS fallback to power-cycle when BSSIDs are redacted or associate fails
        mac_fb_cmds = []
        res_mac_fb = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (mac_fb_cmds.append(cmd) or fake_mac_run(cmd)),
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
            target_bssids=["aa:bb:cc:dd:ee:11"],
            wifi_username="CST2309001",
            wifi_password="pw",
            targeted_connect_fn=lambda **kw: {"targeted": False, "reason": "bssid_redacted"},
        )
        self.assertTrue(res_mac_fb["on_campus"])
        self.assertIn(["networksetup", "-setairportpower", "en0", "off"], mac_fb_cmds)
        self.assertIn(["networksetup", "-setairportpower", "en0", "on"], mac_fb_cmds)

        # 7. get_known_room_bssids merges local + remote and check_room_ap_match exposes known_bssids
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "aps.json"
            fetched = get_known_room_bssids(
                "A2#G11",
                sync_enabled=True,
                cache_path=cp,
                platform="darwin",
                fetch_fn=lambda u, t: (
                    200,
                    json.dumps(
                        {
                            "aps": [
                                {"bssid": "aa:bb:cc:dd:ee:12", "seenCount": 2, "maxSignalPct": 70},
                                {"bssid": "aa:bb:cc:dd:ee:11", "seenCount": 9, "maxSignalPct": 88},
                            ]
                        }
                    ).encode(),
                ),
            )
            self.assertEqual(fetched, ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"])
            record_local_room_ap("A2#G11", "aa:bb:cc:dd:ee:11", signal_pct=92, cache_path=cp, platform="darwin")
            ap_check = check_room_ap_match(
                "A2#G11",
                {"bssid": "aa:bb:cc:dd:ee:99", "redacted": False},
                sync_enabled=False,
                cache_path=cp,
                platform="darwin",
            )
            self.assertEqual(ap_check["status"], "different_ap")
            self.assertEqual(ap_check["known_bssids"], ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"])

        # 8. End-to-end _run_checkin_with_ap_refresh: targets classroom BSSID & excludes rejected AP on retry
        open_cls = [{
            "courseCode": "MAT315",
            "courseName": "Time Series",
            "roomName": "A2#G11",
            "roomNumber": "211",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s1",
            "attendanceStatus": "0",
        }]
        signed_cls = [dict(open_cls[0], attendanceStatus="1")]

        seen_targets = []
        details = []
        submits = []

        def fake_wifi_targeted(force_refresh=False, target_bssids=None, wifi_username="", wifi_password=""):
            if not force_refresh:
                return {"already_on_campus": True, "on_campus": True}
            seen_targets.append((list(target_bssids or []), wifi_username, wifi_password))
            chosen = target_bssids[0] if target_bssids else ""
            res = {"switched": True, "refreshed": True, "ssid": "Student-5G", "on_campus": True}
            if chosen:
                res["targeted_bssid"] = chosen
            return res

        def fake_ap_hint(room, sync_enabled=True):
            if not seen_targets:
                return {
                    "status": "different_ap",
                    "bssid": "aa:bb:cc:dd:ee:99",
                    "known_bssids": ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"],
                }
            return {
                "status": "matched",
                "bssid": seen_targets[-1][0][0],
                "known_bssids": ["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"],
            }

        def fake_checkin_reject_first(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            submits.append(len(seen_targets))
            if len(submits) == 1:
                return {"status": "failed", "message": "Not in classroom range", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 1}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_targeted),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", side_effect=lambda cls, sync_enabled=True, check_ap_fn=None: (check_ap_fn(cls[0]["roomName"], sync_enabled=sync_enabled)["status"] == "matched", "")),
            mock.patch("xmum_attendance.app.check_room_ap_match", side_effect=fake_ap_hint),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_reject_first),
        ):
            outcome, final_wifi = _run_checkin_with_ap_refresh(
                "CST2309001",
                "secret-pw",
                do_refresh=True,
                sync_on=True,
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                on_detail=details.append,
            )

        self.assertEqual(outcome["status"], "signed_in")
        self.assertEqual(final_wifi["targeted_bssid"], "aa:bb:cc:dd:ee:12")
        # Pass 1 targeted both BSSIDs; after Pass 1 rejected ee:11, Pass 2 excluded ee:11 and targeted ee:12!
        self.assertEqual(
            seen_targets,
            [
                (["aa:bb:cc:dd:ee:11", "aa:bb:cc:dd:ee:12"], "CST2309001", "secret-pw"),
                (["aa:bb:cc:dd:ee:12"], "CST2309001", "secret-pw"),
            ],
        )
        self.assertTrue(any("Locked onto classroom AP (aa:bb:cc:dd:ee:11)" in d for d in details))
        self.assertTrue(any("Locked onto classroom AP (aa:bb:cc:dd:ee:12)" in d for d in details))

    def test_wifi_first_time_autoconnect_and_wrong_student_recovery(self):
        import xml.etree.ElementTree as ET
        from xmum_attendance.app import _is_wifi_account_mismatch_error, _run_checkin_with_ap_refresh
        from xmum_attendance.wifi import (
            build_windows_eap_user_xml,
            build_windows_enterprise_profile_xml,
            load_last_wifi_user,
            save_last_wifi_user,
            select_best_visible_campus_aps,
        )

        # 1. Windows WPA2-Enterprise PEAP-MSCHAPv2 profile XML & EAP credential XML validation
        prof_xml = build_windows_enterprise_profile_xml("Student-5G")
        root_prof = ET.fromstring(prof_xml)
        self.assertTrue(root_prof.tag.endswith("WLANProfile"))
        self.assertIn("<hex>53747564656E742D3547</hex>", prof_xml)
        self.assertIn("<authentication>WPA2</authentication>", prof_xml)
        self.assertIn("<useOneX>true</useOneX>", prof_xml)
        self.assertIn("<UseWinLogonCredentials>false</UseWinLogonCredentials>", prof_xml)
        self.assertIn("<DisableUserPromptForServerValidation>false</DisableUserPromptForServerValidation>", prof_xml)

        user_xml = build_windows_eap_user_xml("CST2309001", 'P&ss<word>"123')
        root_user = ET.fromstring(user_xml)
        self.assertTrue(root_user.tag.endswith("EapHostUserCredentials"))
        self.assertIn("<MsChapV2:Username>CST2309001</MsChapV2:Username>", user_xml)
        self.assertIn('<MsChapV2:Password>P&amp;ss&lt;word&gt;"123</MsChapV2:Password>', user_xml)

        # 2. Visible campus AP selector ranks strongest & excludes non-campus SSIDs
        ranked = select_best_visible_campus_aps([
            {"ssid": "Student@APU", "bssid": "aa:bb:cc:dd:ee:01", "signal_pct": 99},
            {"ssid": "Student", "bssid": "aa:bb:cc:dd:ee:02", "signal_pct": 64},
            {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:03", "signal_pct": 62},
        ])
        self.assertEqual([r["ssid"] for r in ranked], ["Student-5G", "Student"])

        # 3. Last Wi-Fi user persistence (never stores passwords; chmod 600 on POSIX)
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "wifi_state.json"
            self.assertEqual(load_last_wifi_user(state_path=sp, platform="darwin"), "")
            save_last_wifi_user("cst2309001", state_path=sp, platform="darwin")
            self.assertEqual(load_last_wifi_user(state_path=sp, platform="darwin"), "CST2309001")
            if os.name == "posix":
                self.assertEqual(os.stat(sp).st_mode & 0o777, 0o600)

        # 4. Portal wrong-student / Wi-Fi account mismatch classifier (EN + ZH, excludes PIN)
        self.assertTrue(_is_wifi_account_mismatch_error("This IP is already used by another student"))
        self.assertTrue(_is_wifi_account_mismatch_error("该IP已被其他学生签到"))
        self.assertTrue(_is_wifi_account_mismatch_error("当前账号不一致，请使用本人Wi-Fi"))
        self.assertFalse(_is_wifi_account_mismatch_error("Invalid PIN code"))
        self.assertFalse(_is_wifi_account_mismatch_error("Not in classroom range"))

        # 5. Windows first-time auto-connect (no saved Student profile -> scans, provisions with creds, connects)
        win_scan_campus = (
            "SSID 1 : Student-5G\n"
            "    BSSID 1 : aa:bb:cc:dd:ee:11\n"
            "         Signal : 82%\n"
            "SSID 2 : Student@APU\n"
            "    BSSID 1 : aa:bb:cc:dd:ee:99\n"
            "         Signal : 95%\n"
        )
        win_ft_cmds = []
        win_ft_provisions = []
        ft_lookups = iter(["129.221.154.149", "10.68.102.2"])

        def mock_win_first_time(cmd):
            win_ft_cmds.append(cmd)
            if cmd == ["netsh", "wlan", "show", "profiles"]:
                return 0, "    All User Profile     : HomeWiFi\n    All User Profile     : Student@APU\n", ""
            if cmd == ["netsh", "wlan", "show", "networks", "mode=bssid"]:
                return 0, win_scan_campus, ""
            return 0, "Connection request was completed successfully.", ""

        res_win_ft = ensure_campus_wifi(
            lookup_fn=lambda _: next(ft_lookups, "10.68.102.2"),
            run_fn=mock_win_first_time,
            sleep_fn=lambda _: None,
            platform="win32",
            wifi_username="CST2309001",
            wifi_password="my-cas-password",
            provision_profile_fn=lambda ssid, u, p: (win_ft_provisions.append((ssid, u, p)) or (True, "")),
        )
        self.assertTrue(res_win_ft["on_campus"])
        self.assertTrue(res_win_ft["provisioned"])
        self.assertEqual(res_win_ft["ssid"], "Student-5G")
        self.assertEqual(win_ft_provisions, [("Student-5G", "CST2309001", "my-cas-password")])
        self.assertIn(["netsh", "wlan", "connect", "name=Student-5G"], win_ft_cmds)

        # Windows first-time off-campus (at home): does NOT provision orphan profile when no campus SSID visible
        win_home_provisions = []
        res_win_home = ensure_campus_wifi(
            lookup_fn=lambda _: "129.221.154.149",
            run_fn=lambda cmd: (
                (0, "    All User Profile     : HomeWiFi\n", "")
                if cmd == ["netsh", "wlan", "show", "profiles"]
                else (0, "SSID 1 : HomeWiFi\n    BSSID 1 : 11:22:33:44:55:66\n         Signal : 90%\n", "")
            ),
            sleep_fn=lambda _: None,
            platform="win32",
            wifi_username="CST2309001",
            wifi_password="my-cas-password",
            provision_profile_fn=lambda ssid, u, p: (win_home_provisions.append((ssid, u, p)) or (True, "")),
        )
        self.assertFalse(res_win_home["on_campus"])
        self.assertEqual(res_win_home["error"], "Campus Wi-Fi not in range")
        self.assertEqual(win_home_provisions, [])

        # 6. Windows forget_and_reauth: deletes ONLY campus profiles, re-provisions with current student's creds
        win_re_cmds = []
        win_re_provisions = []

        def mock_win_reauth(cmd):
            win_re_cmds.append(cmd)
            if cmd == ["netsh", "wlan", "show", "profiles"]:
                return (
                    0,
                    "    All User Profile     : HomeWiFi\n"
                    "    All User Profile     : Student-5G\n"
                    "    All User Profile     : Student\n"
                    "    All User Profile     : Student@APU\n",
                    "",
                )
            if cmd == ["netsh", "wlan", "show", "networks", "mode=bssid"]:
                return 0, win_scan_campus, ""
            return 0, "", ""

        res_win_re = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",  # Already on campus (signed in as Student A!)
            run_fn=mock_win_reauth,
            sleep_fn=lambda _: None,
            platform="win32",
            force_refresh=True,
            forget_and_reauth=True,
            wifi_username="DSC2502221",
            wifi_password="student-b-pw",
            provision_profile_fn=lambda ssid, u, p: (win_re_provisions.append((ssid, u, p)) or (True, "")),
        )
        self.assertTrue(res_win_re["on_campus"])
        self.assertTrue(res_win_re["reauthenticated"])
        self.assertTrue(res_win_re["provisioned"])
        self.assertEqual(res_win_re["forgotten"], ["Student-5G", "Student"])
        self.assertIn(["netsh", "wlan", "disconnect"], win_re_cmds)
        self.assertIn(["netsh", "wlan", "delete", "profile", "name=Student-5G"], win_re_cmds)
        self.assertIn(["netsh", "wlan", "delete", "profile", "name=Student"], win_re_cmds)
        self.assertNotIn(["netsh", "wlan", "delete", "profile", "name=HomeWiFi"], win_re_cmds)
        self.assertNotIn(["netsh", "wlan", "delete", "profile", "name=Student@APU"], win_re_cmds)
        self.assertEqual(win_re_provisions, [("Student-5G", "DSC2502221", "student-b-pw")])
        self.assertIn(["netsh", "wlan", "connect", "name=Student-5G"], win_re_cmds)

        # Windows existing saved profile fails connect -> forgets stale profile, re-provisions & connects
        win_stale_cmds = []
        win_stale_provs = []
        stale_connect_count = {"n": 0}
        stale_lookups = iter(["129.221.154.149", "10.68.102.2"])

        def mock_win_stale(cmd):
            win_stale_cmds.append(cmd)
            if cmd == ["netsh", "wlan", "show", "profiles"]:
                return 0, "    All User Profile     : Student-5G\n", ""
            if cmd == ["netsh", "wlan", "show", "networks", "mode=bssid"]:
                return 0, win_scan_campus, ""
            if cmd[:3] == ["netsh", "wlan", "connect"]:
                stale_connect_count["n"] += 1
                if stale_connect_count["n"] == 1:
                    return 1, "", "Profile failed"
                return 0, "OK", ""
            return 0, "", ""

        res_win_stale = ensure_campus_wifi(
            lookup_fn=lambda _: next(stale_lookups, "10.68.102.2"),
            run_fn=mock_win_stale,
            sleep_fn=lambda _: None,
            platform="win32",
            wifi_username="CST2309001",
            wifi_password="pw",
            provision_profile_fn=lambda ssid, u, p: (win_stale_provs.append((ssid, u, p)) or (True, "")),
        )
        self.assertTrue(res_win_stale["on_campus"])
        self.assertTrue(res_win_stale["provisioned"])
        self.assertEqual(win_stale_provs, [("Student-5G", "CST2309001", "pw")])
        self.assertIn(["netsh", "wlan", "delete", "profile", "name=Student-5G"], win_stale_cmds)

        # 7. macOS first-time auto-connect (no saved Student preferred network -> CoreWLAN 802.1X directly)
        mac_ft_cmds = []
        mac_ft_calls = []

        def mock_mac_no_saved(cmd):
            mac_ft_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tHomeWiFi\n\tStudent@APU\n", ""
            return 0, "", ""

        res_mac_ft = ensure_campus_wifi(
            lookup_fn=lambda _: "129.221.154.149",
            run_fn=mock_mac_no_saved,
            sleep_fn=lambda _: None,
            platform="darwin",
            wifi_username="CST2309001",
            wifi_password="my-cas-password",
            enterprise_connect_fn=lambda **kw: (
                mac_ft_calls.append(kw)
                or {
                    "connected": True,
                    "switched": True,
                    "provisioned": True,
                    "ssid": "Student-5G",
                    "on_campus": True,
                    "address": "10.72.213.240",
                }
            ),
        )
        self.assertTrue(res_mac_ft["on_campus"])
        self.assertTrue(res_mac_ft["provisioned"])
        self.assertEqual(len(mac_ft_calls), 1)
        self.assertFalse(mac_ft_calls[0]["forget_first"])
        self.assertEqual(mac_ft_calls[0]["wifi_username"], "CST2309001")
        self.assertEqual(mac_ft_calls[0]["wifi_password"], "my-cas-password")
        self.assertNotIn(["networksetup", "-setairportnetwork", "en0", "Student-5G"], mac_ft_cmds)

        # macOS first-time off-campus (no campus AP visible) returns cleanly without hanging
        res_mac_home = ensure_campus_wifi(
            lookup_fn=lambda _: "129.221.154.149",
            run_fn=mock_mac_no_saved,
            sleep_fn=lambda _: None,
            platform="darwin",
            wifi_username="CST2309001",
            wifi_password="my-cas-password",
            enterprise_connect_fn=lambda **kw: {"connected": False, "on_campus": False, "reason": "no_campus_network_visible"},
        )
        self.assertFalse(res_mac_home["on_campus"])
        self.assertEqual(res_mac_home["error"], "Campus Wi-Fi not in range")

        # 8. macOS forget_and_reauth: removes ONLY saved campus SSIDs & re-authenticates via CoreWLAN
        mac_re_cmds = []
        mac_re_calls = []

        def mock_mac_saved(cmd):
            mac_re_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tHomeWiFi\n\tStudent-5G\n\tStudent\n\tStudent@APU\n", ""
            return 0, "", ""

        res_mac_re = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",  # Already on campus (signed in as Student A!)
            run_fn=mock_mac_saved,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
            forget_and_reauth=True,
            target_bssids=["aa:bb:cc:dd:ee:11"],
            wifi_username="DSC2502221",
            wifi_password="student-b-pw",
            enterprise_connect_fn=lambda **kw: (
                mac_re_calls.append(kw)
                or {
                    "connected": True,
                    "switched": True,
                    "provisioned": True,
                    "reauthenticated": True,
                    "targeted": True,
                    "targeted_bssid": "aa:bb:cc:dd:ee:11",
                    "ssid": "Student-5G",
                    "on_campus": True,
                    "address": "10.72.213.241",
                }
            ),
        )
        self.assertTrue(res_mac_re["on_campus"])
        self.assertTrue(res_mac_re["reauthenticated"])
        self.assertEqual(res_mac_re["forgotten"], ["Student-5G", "Student"])
        self.assertIn(["networksetup", "-removepreferredwirelessnetwork", "en0", "Student-5G"], mac_re_cmds)
        self.assertIn(["networksetup", "-removepreferredwirelessnetwork", "en0", "Student"], mac_re_cmds)
        self.assertNotIn(["networksetup", "-removepreferredwirelessnetwork", "en0", "HomeWiFi"], mac_re_cmds)
        self.assertNotIn(["networksetup", "-removepreferredwirelessnetwork", "en0", "Student@APU"], mac_re_cmds)
        self.assertEqual(len(mac_re_calls), 1)
        self.assertTrue(mac_re_calls[0]["forget_first"])
        self.assertEqual(mac_re_calls[0]["wifi_username"], "DSC2502221")
        self.assertEqual(mac_re_calls[0]["wifi_password"], "student-b-pw")
        self.assertEqual(mac_re_calls[0]["target_bssids"], ["aa:bb:cc:dd:ee:11"])

        # 9. End-to-end check-in flows in _run_checkin_with_ap_refresh
        open_cls = [{
            "courseCode": "MAT315",
            "courseName": "Time Series",
            "roomName": "A2#G11",
            "roomNumber": "211",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s1",
            "attendanceStatus": "0",
        }]
        signed_cls = [dict(open_cls[0], attendanceStatus="1")]

        # 9A. Connected to Wi-Fi -> sign in SUCCESS (never forgets Wi-Fi, records last_wifi_user)
        ok_wifi_calls = []
        saved_users = []

        def fake_wifi_ok(**kw):
            ok_wifi_calls.append(kw)
            return {"already_on_campus": True, "on_campus": True}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_ok),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(True, "Already on classroom AP (A2#G11)")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "matched", "bssid": "aa:bb:cc:dd:ee:11", "known_bssids": ["aa:bb:cc:dd:ee:11"]}),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value="CST2309001"),
            mock.patch("xmum_attendance.app.save_last_wifi_user", side_effect=saved_users.append),
            mock.patch(
                "xmum_attendance.app._checkin_with_retry",
                side_effect=lambda **kw: (
                    {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                    if kw.get("status_only")
                    else {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                ),
            ),
        ):
            out_ok, _ = _run_checkin_with_ap_refresh("CST2309001", "pw", do_refresh=True, retry_pause_sec=0.0)
        self.assertEqual(out_ok["status"], "signed_in")
        self.assertEqual(len(ok_wifi_calls), 1)
        self.assertFalse(ok_wifi_calls[0].get("forget_and_reauth", False))
        self.assertEqual(saved_users, ["CST2309001"])

        # 9B. Connected to Wi-Fi (another student!) -> sign in FAILS with mismatch error
        #     -> immediately forgets Wi-Fi & re-signs in with student's own creds (preserving room BSSID & fresh session=None) -> SUCCESS!
        reauth_wifi_calls = []
        reauth_sessions = []
        reauth_saved = []
        reauth_details = []

        def fake_wifi_reauth_flow(**kw):
            reauth_wifi_calls.append(kw)
            if kw.get("forget_and_reauth"):
                return {
                    "switched": True,
                    "refreshed": True,
                    "reauthenticated": True,
                    "provisioned": True,
                    "forgotten": ["Student-5G"],
                    "ssid": "Student-5G",
                    "on_campus": True,
                }
            return {"already_on_campus": True, "on_campus": True}

        def fake_checkin_wrong_student(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            reauth_sessions.append(kw.get("session"))
            if len(reauth_sessions) == 1:
                return {"status": "failed", "message": "This IP is already used by another student", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 2}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_reauth_flow),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", side_effect=lambda cls, sync_enabled=True, check_ap_fn=None: (check_ap_fn(cls[0]["roomName"], sync_enabled=sync_enabled)["status"] == "matched", "Already on classroom AP (A2#G11)")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "matched", "bssid": "aa:bb:cc:dd:ee:11", "known_bssids": ["aa:bb:cc:dd:ee:11"]}),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value=""),
            mock.patch("xmum_attendance.app.save_last_wifi_user", side_effect=reauth_saved.append),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_wrong_student),
        ):
            out_re, wifi_re = _run_checkin_with_ap_refresh(
                "DSC2502221", "student-b-pw", do_refresh=True, retry_pause_sec=0.0, on_detail=reauth_details.append
            )
        self.assertEqual(out_re["status"], "signed_in")
        self.assertTrue(wifi_re["reauthenticated"])
        self.assertEqual(len(reauth_wifi_calls), 2)
        self.assertTrue(reauth_wifi_calls[1]["forget_and_reauth"])
        self.assertEqual(reauth_wifi_calls[1]["wifi_username"], "DSC2502221")
        self.assertEqual(reauth_wifi_calls[1]["wifi_password"], "student-b-pw")
        # Must NOT exclude the valid classroom BSSID when switching Wi-Fi credentials!
        self.assertEqual(reauth_wifi_calls[1]["target_bssids"], ["aa:bb:cc:dd:ee:11"])
        # Retry after Wi-Fi re-auth must establish a fresh portal session (session=None)
        self.assertEqual(reauth_sessions, [{"t": 1}, None])
        self.assertEqual(reauth_saved, ["DSC2502221"])
        self.assertTrue(any("forgetting Wi-Fi" in d for d in reauth_details))

        # 9C. Account switched (last_wifi_user == CST2309001, current == DSC2502221) + generic portal failure
        #     -> immediately forgets Wi-Fi & re-signs in with DSC2502221's credentials -> SUCCESS!
        sw_wifi_calls = []
        sw_submits = []

        def fake_checkin_sw(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            sw_submits.append(kw.get("session"))
            if len(sw_submits) == 1:
                return {"status": "failed", "message": "Sign-in failed", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 2}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda **kw: (sw_wifi_calls.append(kw) or ({"switched": True, "reauthenticated": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True} if kw.get("forget_and_reauth") else {"already_on_campus": True, "on_campus": True}))),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(True, "Matched")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "matched", "bssid": "aa:bb:cc:dd:ee:11", "known_bssids": ["aa:bb:cc:dd:ee:11"]}),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value="CST2309001"),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_sw),
        ):
            out_sw, _ = _run_checkin_with_ap_refresh("DSC2502221", "student-b-pw", do_refresh=True, retry_pause_sec=0.0)
        self.assertEqual(out_sw["status"], "signed_in")
        self.assertEqual(len(sw_wifi_calls), 2)
        self.assertTrue(sw_wifi_calls[1]["forget_and_reauth"])

        # 9D. Connected to Wi-Fi (do_refresh=False) -> fails because of another student -> forgets & re-signs in -> SUCCESS!
        nr_wifi_calls = []
        nr_submits = []

        def fake_checkin_nr(**kw):
            nr_submits.append(kw.get("session"))
            if len(nr_submits) == 1:
                return {"status": "failed", "message": "该IP已被其他学生使用", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 2}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda **kw: (nr_wifi_calls.append(kw) or ({"switched": True, "reauthenticated": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True} if kw.get("forget_and_reauth") else {"already_on_campus": True, "on_campus": True}))),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value=""),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_nr),
        ):
            out_nr, wifi_nr = _run_checkin_with_ap_refresh("DSC2502221", "student-b-pw", do_refresh=False, retry_pause_sec=0.0)
        self.assertEqual(out_nr["status"], "signed_in")
        self.assertTrue(wifi_nr["reauthenticated"])
        self.assertEqual(len(nr_wifi_calls), 2)
        self.assertTrue(nr_wifi_calls[1]["forget_and_reauth"])

        # 9E. Unknown last_wifi_user + generic failure on matched AP (after normal refresh passes fail)
        #     -> final recovery forgets Wi-Fi & re-signs in once with student's own creds -> SUCCESS!
        gen_wifi_calls = []
        gen_reauthed = {"done": False}

        def fake_wifi_gen(**kw):
            gen_wifi_calls.append(kw)
            if kw.get("forget_and_reauth"):
                gen_reauthed["done"] = True
                return {"switched": True, "refreshed": True, "reauthenticated": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True}
            if not kw.get("force_refresh"):
                return {"already_on_campus": True, "on_campus": True}
            return {"switched": True, "refreshed": True, "ssid": "Student-5G", "on_campus": True}

        def fake_checkin_gen(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            if not gen_reauthed["done"]:
                return {"status": "failed", "message": "Not in classroom range", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 2}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_gen),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", side_effect=lambda cls, sync_enabled=True, check_ap_fn=None: (check_ap_fn(cls[0]["roomName"], sync_enabled=sync_enabled)["status"] == "matched", "Matched")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "matched", "bssid": "aa:bb:cc:dd:ee:11", "known_bssids": ["aa:bb:cc:dd:ee:11"]}),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value=""),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_gen),
        ):
            out_gen, wifi_gen = _run_checkin_with_ap_refresh(
                "DSC2502221", "student-b-pw", do_refresh=True, max_refresh_attempts=2, retry_pause_sec=0.0
            )
        self.assertEqual(out_gen["status"], "signed_in")
        self.assertTrue(wifi_gen["reauthenticated"])
        reauth_calls = [c for c in gen_wifi_calls if c.get("forget_and_reauth")]
        self.assertEqual(len(reauth_calls), 1)
        self.assertEqual(reauth_calls[0]["target_bssids"], ["aa:bb:cc:dd:ee:11"])

        # 9F. First-time user (not on campus yet) -> initial auto-connect provisions Wi-Fi & checks in immediately (0 extra refreshes!)
        ft_wifi_calls = []

        def fake_wifi_ft_e2e(**kw):
            ft_wifi_calls.append(kw)
            return {"switched": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True, "address": "10.68.102.2"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_ft_e2e),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(False, "")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "unknown"}),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value=""),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch(
                "xmum_attendance.app._checkin_with_retry",
                side_effect=lambda **kw: (
                    {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                    if kw.get("status_only")
                    else {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                ),
            ),
        ):
            out_ft, wifi_ft = _run_checkin_with_ap_refresh("CST2309001", "pw", do_refresh=True, retry_pause_sec=0.0)
        self.assertEqual(out_ft["status"], "signed_in")
        self.assertTrue(wifi_ft["provisioned"])
        # Exactly 1 Wi-Fi call: did NOT disconnect the freshly provisioned connection!
        self.assertEqual(len(ft_wifi_calls), 1)
        self.assertEqual(ft_wifi_calls[0]["wifi_username"], "CST2309001")
        self.assertEqual(ft_wifi_calls[0]["wifi_password"], "pw")

        # 9G. Single-attempt cap & auth_failed guard (no infinite loop / no RADIUS spam)
        cap_wifi_calls = []
        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda **kw: (cap_wifi_calls.append(kw) or ({"switched": True, "reauthenticated": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True} if kw.get("forget_and_reauth") else {"already_on_campus": True, "on_campus": True}))),
            mock.patch("xmum_attendance.app.should_skip_wifi_refresh", return_value=(True, "Matched")),
            mock.patch("xmum_attendance.app.check_room_ap_match", return_value={"status": "matched", "bssid": "aa:bb:cc:dd:ee:11", "known_bssids": ["aa:bb:cc:dd:ee:11"]}),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value="CST2309001"),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch(
                "xmum_attendance.app._checkin_with_retry",
                side_effect=lambda **kw: (
                    {"status": "status_only", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                    if kw.get("status_only")
                    else {"status": "failed", "message": "This IP is already used by another student", "classes": open_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                ),
            ),
        ):
            out_cap, _ = _run_checkin_with_ap_refresh("DSC2502221", "pw", do_refresh=True, max_refresh_attempts=2, retry_pause_sec=0.0)
        self.assertEqual(out_cap["status"], "failed")
        self.assertEqual(len([c for c in cap_wifi_calls if c.get("forget_and_reauth")]), 1)

        # First-time 802.1X auth_failed must not retry ensure_campus_wifi again
        authfail_wifi_calls = []
        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda **kw: (authfail_wifi_calls.append(kw) or {"switched": False, "on_campus": False, "auth_failed": True, "error": "802.1X rejected"})),
            mock.patch("xmum_attendance.app._checkin_with_retry", return_value={"status": "failed", "message": "Not on campus", "classes": open_cls}),
        ):
            out_af, wifi_af = _run_checkin_with_ap_refresh("CST2309001", "wrong-pw", do_refresh=True, max_refresh_attempts=3, retry_pause_sec=0.0)
        self.assertEqual(out_af["status"], "failed")
        self.assertTrue(wifi_af["auth_failed"])
        self.assertEqual(len(authfail_wifi_calls), 1)

        # 9H. Expired Wi-Fi session holding stale 10.x.x.x IP raises PortalError("Network error: ...")
        #     -> automatically forgets & re-signs into Wi-Fi (both do_refresh=False and do_refresh=True) -> SUCCESS!
        exp_nr_calls = []
        exp_nr_reauthed = {"done": False}

        def fake_wifi_exp_nr(**kw):
            exp_nr_calls.append(kw)
            if kw.get("forget_and_reauth"):
                exp_nr_reauthed["done"] = True
                return {"switched": True, "reauthenticated": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True}
            return {"already_on_campus": True, "on_campus": True}

        def fake_checkin_exp_nr(**kw):
            if not exp_nr_reauthed["done"]:
                raise PortalError("Network error: timed out")
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 2}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_exp_nr),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value="CST2309001"),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_exp_nr),
        ):
            out_exp_nr, wifi_exp_nr = _run_checkin_with_ap_refresh("CST2309001", "pw", do_refresh=False, retry_pause_sec=0.0)
        self.assertEqual(out_exp_nr["status"], "signed_in")
        self.assertTrue(wifi_exp_nr["reauthenticated"])
        self.assertEqual(len(exp_nr_calls), 2)
        self.assertTrue(exp_nr_calls[1]["forget_and_reauth"])

        exp_rf_calls = []
        exp_rf_reauthed = {"done": False}

        def fake_wifi_exp_rf(**kw):
            exp_rf_calls.append(kw)
            if kw.get("forget_and_reauth"):
                exp_rf_reauthed["done"] = True
                return {"switched": True, "refreshed": True, "reauthenticated": True, "provisioned": True, "ssid": "Student-5G", "on_campus": True}
            if not kw.get("force_refresh"):
                return {"already_on_campus": True, "on_campus": True}
            return {"switched": True, "refreshed": True, "ssid": "Student-5G", "on_campus": True}

        def fake_checkin_exp_rf(**kw):
            if not exp_rf_reauthed["done"]:
                raise PortalError("Network error: connection reset")
            return {"status": "signed_in", "results": signed_cls, "classes": signed_cls, "session": {"t": 2}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=fake_wifi_exp_rf),
            mock.patch("xmum_attendance.app.load_last_wifi_user", return_value="CST2309001"),
            mock.patch("xmum_attendance.app.save_last_wifi_user"),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=fake_checkin_exp_rf),
        ):
            out_exp_rf, wifi_exp_rf = _run_checkin_with_ap_refresh("CST2309001", "pw", do_refresh=True, retry_pause_sec=0.0)
        self.assertEqual(out_exp_rf["status"], "signed_in")
        self.assertTrue(wifi_exp_rf["reauthenticated"])
        self.assertEqual(len([c for c in exp_rf_calls if c.get("forget_and_reauth")]), 1)

        # Non-network PortalError (e.g. HTTP 500 from portal) must NOT forget Wi-Fi
        http500_calls = []
        with (
            mock.patch("xmum_attendance.app.ensure_campus_wifi", side_effect=lambda **kw: (http500_calls.append(kw) or {"already_on_campus": True, "on_campus": True})),
            mock.patch("xmum_attendance.app._checkin_with_retry", side_effect=PortalError("Academic API HTTP 500")),
        ):
            with self.assertRaises(PortalError):
                _run_checkin_with_ap_refresh("CST2309001", "pw", do_refresh=False, retry_pause_sec=0.0)
        self.assertEqual([c for c in http500_calls if c.get("forget_and_reauth")], [])

    def test_skipped_earlier_class_never_blocks_current_class(self):
        from xmum_attendance.app import _open_room_names, _run_checkin_with_ap_refresh
        from xmum_attendance.wifi import should_skip_wifi_refresh

        myt = dt.timezone(dt.timedelta(hours=8))
        now_1512 = dt.datetime(2026, 12, 16, 15, 12, tzinfo=myt)

        skipped_morning = {
            "arrangeDate": "2026-12-16",
            "courseCode": "CST401*",
            "courseName": "Software Engineering",
            "roomName": "A1#213",
            "roomNumber": "175",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s_morning",
            "attendanceStatus": "0",
            "studentCourseSign": "2",
            "isEnd": False,
            "teacherMarkedAbsentLocked": False,
        }
        active_afternoon = {
            "arrangeDate": "2026-12-16",
            "courseCode": "MAT203",
            "courseName": "Statistics",
            "roomName": "A4#G10",
            "roomNumber": "140",
            "startClassTime": "15:00",
            "endClassTime": "17:00",
            "settingId": "s_afternoon",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
            "isEnd": False,
            "teacherMarkedAbsentLocked": False,
        }
        yesterday_skipped = dict(active_afternoon, arrangeDate="2026-12-15", settingId="s_yest", studentCourseSign="")
        tomorrow_preset = dict(active_afternoon, arrangeDate="2026-12-17", settingId="s_tom", studentCourseSign="0")
        early_open = dict(active_afternoon, startClassTime="15:15", endClassTime="17:15", settingId="s_early", studentCourseSign="0")
        locked_absent = dict(active_afternoon, settingId="s_locked", teacherMarkedAbsentLocked=True)
        ended_by_time_only = dict(skipped_morning, studentCourseSign="")

        # 1. Status & ended helpers across portal flags and time-based defense-in-depth
        self.assertTrue(is_class_ended(skipped_morning, now=now_1512))
        self.assertFalse(is_open_for_student(skipped_morning, now=now_1512))
        self.assertTrue(is_class_ended(ended_by_time_only, now=now_1512))
        self.assertFalse(is_open_for_student(ended_by_time_only, now=now_1512))
        self.assertTrue(is_class_ended(yesterday_skipped, now=now_1512))
        self.assertFalse(is_open_for_student(yesterday_skipped, now=now_1512))
        self.assertFalse(is_open_for_student(tomorrow_preset, now=now_1512))
        self.assertFalse(is_open_for_student(locked_absent, now=now_1512))
        self.assertFalse(is_open_for_student(dict(active_afternoon, isEnd=True), now=now_1512))
        self.assertTrue(is_open_for_student(active_afternoon, now=now_1512))
        self.assertTrue(is_open_for_student(early_open, now=now_1512))

        # 2. Prioritization for simultaneous open classes (e.g. back-to-back at 12:00 and 12:02)
        c_10 = dict(skipped_morning, studentCourseSign="1")
        c_12 = dict(active_afternoon, startClassTime="12:00", endClassTime="14:00")
        self.assertEqual([c["settingId"] for c in prioritize_open_classes([c_10, c_12], "12:00")], ["s_afternoon", "s_morning"])
        self.assertEqual([c["settingId"] for c in prioritize_open_classes([c_10, c_12], "12:02")], ["s_afternoon", "s_morning"])
        self.assertEqual(
            [c["settingId"] for c in select_open_classes([c_10, c_12], today_iso="2026-12-16", now_hhmm="12:00", target_setting_id="s_morning")],
            ["s_morning"],
        )

        # 3. run_attendance_checkin submits ONLY active afternoon class (never skipped morning class),
        #    and re-running after sign-in returns already_signed_in (0 submits)
        state = {"signed_afternoon": False, "submitted_ids": []}

        def handler(url, method, headers, data, tr):
            if "selectXnXqListTy" in url:
                return 200, {}, json.dumps({"data": [{"semester": "2026/09", "sfdqxq": "1"}]}).encode()
            if "attendanceStudent/query/opt" in url:
                rec_afternoon = dict(active_afternoon, attendanceStatus="1" if state["signed_afternoon"] else "0")
                return 200, {}, json.dumps({"data": {"records": [skipped_morning, rec_afternoon]}}).encode()
            if "updateStuAttendance" in url:
                payload = json.loads(data.decode())
                state["submitted_ids"].append(payload["settingId"])
                self.assertEqual(payload["settingId"], "s_afternoon")
                state["signed_afternoon"] = True
                return 200, {}, json.dumps({"meta": {"success": True, "statusCode": 200}, "data": True}).encode()
            raise AssertionError(url)

        sess = {"transport": FakeTransport(handler), "auth_token": "jwt", "extra_headers": {}}
        res1 = run_attendance_checkin("CST2309001", "pw", login_fn=lambda u, p: sess, now=now_1512)
        self.assertEqual(res1["status"], "signed_in")
        self.assertEqual(state["submitted_ids"], ["s_afternoon"])
        self.assertEqual(res1["results"][0]["courseCode"], "MAT203")
        self.assertTrue(res1["results"][0]["verified"])

        res2 = run_attendance_checkin("CST2309001", "pw", login_fn=lambda u, p: sess, now=now_1512)
        self.assertEqual(res2["status"], "already_signed_in")
        self.assertEqual(res2["course"]["courseCode"], "MAT203")
        self.assertEqual(state["submitted_ids"], ["s_afternoon"])

        # 4. Partial success when two classes are genuinely open simultaneously (e.g. 11:58 early open):
        #    skipped earlier class fails while current class succeeds -> overall status is signed_in with current class first!
        now_1158 = dt.datetime(2026, 12, 16, 11, 58, tzinfo=myt)
        partial_state = {"signed_12": False}

        def partial_handler(url, method, headers, data, tr):
            if "selectXnXqListTy" in url:
                return 200, {}, json.dumps({"data": [{"semester": "2026/09", "sfdqxq": "1"}]}).encode()
            if "attendanceStudent/query/opt" in url:
                rec12 = dict(c_12, attendanceStatus="1" if partial_state["signed_12"] else "0")
                return 200, {}, json.dumps({"data": {"records": [c_10, rec12]}}).encode()
            if "updateStuAttendance" in url:
                payload = json.loads(data.decode())
                if payload["settingId"] == "s_morning":
                    return 200, {}, json.dumps({"meta": {"success": False, "message": "Not in A1#213"}, "data": False}).encode()
                partial_state["signed_12"] = True
                return 200, {}, json.dumps({"meta": {"success": True, "statusCode": 200}, "data": True}).encode()
            raise AssertionError(url)

        sess_partial = {"transport": FakeTransport(partial_handler), "auth_token": "jwt", "extra_headers": {}}
        res_partial = run_attendance_checkin("CST2309001", "pw", login_fn=lambda u, p: sess_partial, now=now_1158)
        self.assertEqual(res_partial["status"], "signed_in")
        self.assertEqual(res_partial["results"][0]["settingId"], "s_afternoon")
        self.assertEqual(res_partial["message"], "")

        # 5. Desktop AP refresh & should_skip_wifi_refresh ignore skipped morning room (A1#213) and target A4#G10 only
        checked_rooms = []
        with mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-16", "15:12", 2026, 12)):
            self.assertEqual(_open_room_names([skipped_morning, active_afternoon]), ["A4#G10"])
            skip, reason = should_skip_wifi_refresh(
                [skipped_morning, active_afternoon],
                check_ap_fn=lambda room, sync_enabled=True: (
                    checked_rooms.append(room) or {"status": "matched" if room == "A4#G10" else "different_ap"}
                ),
                lookup_fn=lambda _: "10.68.102.2",
                platform="win32",
            )
        self.assertTrue(skip)
        self.assertEqual(checked_rooms, ["A4#G10"])
        self.assertIn("A4#G10", reason)

        ap_rooms_seen = []
        signed_afternoon_cls = [skipped_morning, dict(active_afternoon, attendanceStatus="1")]
        with (
            mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-16", "15:12", 2026, 12)),
            mock.patch("xmum_attendance.app.ensure_campus_wifi", return_value={"already_on_campus": True, "on_campus": True}),
            mock.patch("xmum_attendance.app.check_room_ap_match", side_effect=lambda room, sync_enabled=True: (ap_rooms_seen.append(room) or {"status": "matched", "bssid": "aa:bb:cc:dd:ee:02"})),
            mock.patch("xmum_attendance.wifi._default_lookup", return_value="10.68.102.2"),
            mock.patch(
                "xmum_attendance.app._checkin_with_retry",
                side_effect=lambda **kw: (
                    {"status": "status_only", "classes": [skipped_morning, active_afternoon], "session": {"t": 1}, "semester_id": "2026/09"}
                    if kw.get("status_only")
                    else {"status": "signed_in", "results": [signed_afternoon_cls[1]], "classes": signed_afternoon_cls, "session": {"t": 1}, "semester_id": "2026/09"}
                ),
            ),
        ):
            out_desk, _ = _run_checkin_with_ap_refresh("CST2309001", "pw", do_refresh=True, retry_pause_sec=0.0)
        self.assertEqual(out_desk["status"], "signed_in")
        self.assertEqual(ap_rooms_seen, ["A4#G10"])

        # 6. Watcher & adaptive polling ignore skipped morning class (no 8s spam loop, no false alert)
        both_done = [skipped_morning, dict(active_afternoon, attendanceStatus="1")]
        delay_done, nxt_done = compute_next_poll_delay(both_done, "15:12", active_interval=8.0)
        self.assertGreater(delay_done, 8.0)
        self.assertIsNone(nxt_done)

        alerts = []
        watcher = AttendanceWatcher(
            "CST2309001", "pw",
            check_fn=lambda u, p, **kw: {"status": "status_only", "date_iso": "2026-12-16", "classes": both_done},
            notify_fn=lambda t, m: alerts.append((t, m)) or True,
            now_fn=lambda: ("2026-12-16", "15:12", 2026, 12),
        )
        _, newly, _ = watcher.poll_once()
        self.assertEqual(newly, [])
        self.assertEqual(alerts, [])

        # 7. Android Termux script parity
        root = Path(__file__).resolve().parent.parent
        android_py = root / "mobile" / "android" / "android_checkin.py"
        ns = {}
        exec(compile(android_py.read_text(encoding="utf-8"), str(android_py), "exec"), ns)
        self.assertTrue(ns["_is_class_ended"](skipped_morning, today_iso="2026-12-16", now_hhmm="15:12"))
        self.assertFalse(ns["_is_open_for_student"](skipped_morning, today_iso="2026-12-16", now_hhmm="15:12"))
        self.assertTrue(ns["_is_open_for_student"](active_afternoon, today_iso="2026-12-16", now_hhmm="15:12"))
        self.assertEqual(
            [c["settingId"] for c in ns["_prioritize_open_classes"]([c_10, c_12], "12:00")],
            ["s_afternoon", "s_morning"],
        )

    def test_desktop_webview_bridge_security_flows_and_assets(self):
        from xmum_attendance.client import get_kl_now
        from xmum_attendance.desktop_bridge import DesktopBridgeServer, DesktopController

        root = Path(__file__).resolve().parent.parent
        html_path = root / "xmum_attendance" / "ui_assets" / "desktop.html"
        self.assertTrue(html_path.is_file())
        html_src = html_path.read_text(encoding="utf-8")
        self.assertIn("cubic-bezier(0.33, 1, 0.68, 1)", html_src)
        self.assertIn("prefers-reduced-motion", html_src)
        self.assertIn("seg-thumb", html_src)
        self.assertIn("check-path", html_src)

        store = {"active": "CST2309001", "accounts": {"CST2309001": "wrong_pw", "DSC2502221": "pw2"}}
        prefs_box = {"refresh_wifi": True}
        seen_targets = []
        tray_updates = []
        quit_called = []

        today_iso = get_kl_now()[0]
        skipped_morning = {
            "arrangeDate": today_iso,
            "courseCode": "CST401*",
            "courseName": "Software Engineering",
            "roomName": "A1#213",
            "roomNumber": "175",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s_morning",
            "attendanceStatus": "0",
            "studentCourseSign": "2",
        }
        signed_afternoon = {
            "arrangeDate": today_iso,
            "courseCode": "MAT203",
            "courseName": "Statistics",
            "roomName": "A4#G10",
            "roomNumber": "140",
            "startClassTime": "15:00",
            "endClassTime": "17:00",
            "settingId": "s_afternoon",
            "attendanceStatus": "1",
            "studentCourseSign": "1",
        }

        def fake_runner(u, p, **kw):
            seen_targets.append((u, kw.get("target_setting_id")))
            if p == "wrong_pw":
                raise AuthError("CAS rejected your password.", cas_code="PASSERROR")
            return {
                "status": "signed_in",
                "date_iso": today_iso,
                "semester_id": "2026/09",
                "results": [signed_afternoon],
                "classes": [skipped_morning, signed_afternoon],
                "session": {"tok": 1},
            }, {"on_campus": True}

        def fake_fetch_date(u, p, date_iso=None, **_kw):
            return {
                "status": "status_only",
                "date_iso": date_iso,
                "semester_id": "2026/09",
                "classes": [signed_afternoon],
                "session": {"tok": 1},
            }

        def save_cred(u, p):
            store["accounts"][u] = p
            store["active"] = u

        def load_cred():
            a = store["active"]
            return (a, store["accounts"][a]) if a in store["accounts"] else ("", "")

        args = argparse.Namespace(
            reset=False,
            no_ap_sync=True,
            no_wifi_refresh=False,
            no_wifi_switch=False,
            status=False,
            code="",
            ap_hud=False,
        )
        ctrl = DesktopController(
            args,
            on_tray_status=lambda t, s: tray_updates.append((t, s)),
            on_quit=lambda: quit_called.append(True),
            checkin_runner=fake_runner,
            fetch_date_fn=fake_fetch_date,
            load_creds_fn=load_cred,
            save_creds_fn=save_cred,
            list_accounts_fn=lambda: list(store["accounts"].keys()),
            switch_account_fn=lambda u: store.__setitem__("active", u),
            remove_account_fn=lambda u: store["accounts"].pop(u, None),
            load_prefs_fn=lambda: dict(prefs_box),
            save_prefs_fn=lambda p: prefs_box.update(p),
            enable_background_threads=False,
        )
        bridge = DesktopBridgeServer(ctrl, html_path=html_path)
        url = bridge.start()
        try:
            base = f"http://127.0.0.1:{bridge.port}"
            ctrl.start()

            def wait_screen(expected_screen: str, timeout: float = 3.0) -> dict:
                deadline = time.time() + timeout
                while time.time() < deadline:
                    st = ctrl.get_state()
                    if st["view"].get("screen") == expected_screen:
                        return st
                    time.sleep(0.02)
                return ctrl.get_state()

            # 1. Unauthenticated access to /, /api/state, and /api/action is rejected with 403
            for bad_url in (f"{base}/", f"{base}/api/state"):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_url)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

            bad_origin_req = urllib.request.Request(
                f"{base}/api/action",
                data=json.dumps({"action": "checkin"}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "X-XMUM-Token": bridge.token,
                    "Origin": "https://evil.example.com",
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_origin_req)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()

            # 2. Bootstrapped HTML & icon asset serve cleanly with CSP & no-store
            with urllib.request.urlopen(url) as resp:
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("default-src 'self'", resp.headers.get("Content-Security-Policy", ""))
                self.assertIn(bridge.token, body)
                self.assertNotIn("wrong_pw", body)

            with urllib.request.urlopen(f"{base}/assets/icon.png") as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.read().startswith(b"\x89PNG"))

            def post_action(payload: dict) -> dict:
                req = urllib.request.Request(
                    f"{base}/api/action",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-XMUM-Token": bridge.token,
                        "Origin": base,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    return json.loads(r.read().decode("utf-8"))

            # 3. Multiple saved accounts launch into Account Chooser; picking CST2309001 hits PASSERROR inline recovery
            st_choose = wait_screen("login")
            self.assertTrue(st_choose["view"]["chooserMode"])
            self.assertFalse(st_choose["view"]["canGoBack"])
            post_action({"action": "use_saved_account", "username": "CST2309001"})
            st_err = wait_screen("error")
            self.assertTrue(st_err["view"]["isAuthError"])
            self.assertTrue(st_err["view"]["canInlinePw"])
            self.assertNotIn("wrong_pw", json.dumps(st_err))

            # 4. Inline password update recovers -> signed_in with skipped morning class badged Absent!
            post_action({"action": "update_password", "username": "CST2309001", "password": "good_pw"})
            st_ok = wait_screen("today")
            self.assertEqual(st_ok["view"]["kind"], "signed_in")
            badges = {c["courseCode"]: (c["badge"], c["badgeTone"], c["canCheckin"]) for c in st_ok["view"]["classes"]}
            self.assertEqual(badges["CST401*"], ("Absent", "danger", False))
            self.assertEqual(badges["MAT203"], ("Signed In", "success", False))
            self.assertTrue(any("Signed in: MAT203" in t for t, _ in tray_updates))

            # 5. Row-level Check In forwards targetSettingId, Yesterday tab loads schedule, prefs persist
            post_action({"action": "checkin", "targetSettingId": "s_afternoon"})
            wait_screen("today")
            self.assertIn(("CST2309001", "s_afternoon"), seen_targets)

            post_action({"action": "load_day", "dayKey": "yesterday"})
            st_yest = wait_screen("schedule")
            self.assertEqual(st_yest["view"]["dayKey"], "yesterday")
            self.assertEqual(len(st_yest["view"]["classes"]), 1)

            post_action({"action": "set_pref", "key": "refresh_wifi", "value": False})
            self.assertFalse(prefs_box["refresh_wifi"])
            self.assertFalse(ctrl.get_state()["prefs"]["refresh_wifi"])

            # 6. Week stepping (step_day beyond +/-1) and open_portal action
            post_action({"action": "step_day", "delta": -1})
            st_d2 = wait_screen("schedule")
            self.assertEqual(st_d2["view"]["dayOffset"], -2)
            self.assertEqual(st_d2["view"]["dayKey"], "custom")
            self.assertNotIn("CST2309001", st_d2["view"]["dateLabel"])

            post_action({"action": "load_day", "dayKey": "today"})
            st_back = wait_screen("today")
            self.assertEqual(st_back["view"]["dayOffset"], 0)
        finally:
            bridge.stop()

    def test_desktop_smart_auto_checkin_and_portal_shortcut(self):
        from xmum_attendance.client import PORTAL_ATTENDANCE_URL
        from xmum_attendance.desktop_bridge import DesktopController

        prefs_box = {"refresh_wifi": True, "auto_checkin_ap": False}
        opened_urls = []
        notifications = []
        restores = []
        runner_calls = []
        ap_state = {"status": "matched"}
        fail_next = {"flag": False}

        open_cls = {
            "arrangeDate": "2026-12-16",
            "courseCode": "CST305",
            "courseName": "Computer Networks",
            "roomName": "A2#G11",
            "roomNumber": "120",
            "startClassTime": "14:00",
            "endClassTime": "16:00",
            "settingId": "s_net",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
        }

        def fake_runner(u, p, **kw):
            runner_calls.append({"user": u, "target": kw.get("target_setting_id"), "do_refresh": kw.get("do_refresh")})
            if fail_next["flag"]:
                return {
                    "status": "failed",
                    "date_iso": "2026-12-16",
                    "semester_id": "2026/09",
                    "classes": [open_cls],
                    "message": "Invalid PIN code",
                }, {"on_campus": True}
            signed = dict(open_cls, attendanceStatus="1")
            return {
                "status": "signed_in",
                "date_iso": "2026-12-16",
                "semester_id": "2026/09",
                "results": [signed],
                "classes": [signed],
                "session": {"tok": 1},
            }, {"on_campus": True}

        args = argparse.Namespace(
            reset=False,
            no_ap_sync=False,
            no_wifi_refresh=False,
            no_wifi_switch=False,
            status=False,
            code="",
            ap_hud=False,
        )
        ctrl = DesktopController(
            args,
            on_restore_window=lambda: restores.append(True),
            checkin_runner=fake_runner,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: dict(prefs_box),
            save_prefs_fn=lambda p: prefs_box.update(p),
            check_ap_fn=lambda room, **_kw: dict(ap_state),
            notify_fn=lambda t, m: notifications.append((t, m)),
            open_url_fn=lambda u: opened_urls.append(u),
            enable_background_threads=False,
        )

        # Open Portal shortcut invokes hardcoded XMUM portal URL
        res_portal = ctrl.handle_action({"action": "open_portal"})
        self.assertTrue(res_portal["ok"])
        self.assertEqual(opened_urls, [PORTAL_ATTENDANCE_URL])

        # Default opt-in OFF: watcher shows open_alert, notifies, restores window, does NOT auto-submit
        self.assertFalse(ctrl.get_state()["prefs"]["auto_checkin_ap"])
        self.assertEqual(ctrl._handle_watcher_open([open_cls], [open_cls]), "alert")
        self.assertEqual(len(runner_calls), 0)
        self.assertEqual(len(restores), 1)
        self.assertEqual(ctrl.get_state()["view"]["screen"], "open_alert")
        self.assertEqual(notifications[-1][0], "Attendance open")

        # Enable opt-in auto_checkin_ap, but AP is NOT matched -> still alerts, never auto-submits
        ctrl.handle_action({"action": "set_pref", "key": "auto_checkin_ap", "value": True})
        self.assertTrue(prefs_box["auto_checkin_ap"])
        ap_state["status"] = "different_ap"
        self.assertEqual(ctrl._handle_watcher_open([open_cls], [open_cls]), "alert")
        self.assertEqual(len(runner_calls), 0)

        # AP matched -> auto check-in runs with do_refresh=False and sends confirmation notification without popping window
        ap_state["status"] = "matched"
        restores_before = len(restores)
        self.assertEqual(ctrl._handle_watcher_open([open_cls], [open_cls]), "auto_checkin")
        deadline = time.time() + 3.0
        while time.time() < deadline and ctrl.get_state()["view"].get("screen") != "today":
            time.sleep(0.02)
        self.assertEqual(ctrl.get_state()["view"]["screen"], "today")
        self.assertEqual(ctrl.get_state()["view"]["headline"], "Signed in")
        self.assertEqual(runner_calls[-1]["target"], "s_net")
        self.assertFalse(runner_calls[-1]["do_refresh"])
        self.assertEqual(len(restores), restores_before)
        self.assertEqual(notifications[-1][0], "Signed in automatically")

        # Auto check-in failure (PIN required) notifies AND restores window so student can enter PIN
        ctrl._auto_checked_ids.clear()
        fail_next["flag"] = True
        self.assertEqual(ctrl._handle_watcher_open([open_cls], [open_cls]), "auto_checkin")
        deadline = time.time() + 3.0
        while time.time() < deadline and ctrl.get_state()["view"].get("screen") != "error":
            time.sleep(0.02)
        st_pin = ctrl.get_state()["view"]
        self.assertEqual(st_pin["screen"], "error")
        self.assertTrue(st_pin["askPin"])
        self.assertEqual(len(restores), restores_before + 1)
        self.assertEqual(notifications[-1][0], "PIN required")

    def test_attendance_rate_safe_skips_and_desktop_stats_tab(self):
        from xmum_attendance.client import compute_attendance_summary
        from xmum_attendance.desktop_bridge import DesktopController

        course_records = [
            {
                "courseId": "1",
                "courseCode": "MAT315",
                "courseName": "Time Series",
                "termId": "2026/09",
                "attendedCount": 19,
                "absentCount": 4,
                "attendedLearningTime": 38,
                "absenceHours": 8,
                "actualLearningTime": 46,
                "attendanceRatePercent": 83,
                "noPhysicalClass": False,
            },
            {
                "courseId": "2",
                "courseCode": "AIT103",
                "courseName": "Intelligence App",
                "termId": "2026/09",
                "attendedCount": 20,
                "absentCount": 3,
                "attendedLearningTime": 29,
                "absenceHours": 5,
                "actualLearningTime": 34,
                "attendanceRatePercent": 85,
                "noPhysicalClass": False,
            },
            {
                "courseId": "3",
                "courseCode": "CST100",
                "courseName": "Tight Course",
                "termId": "2026/09",
                "attendedCount": 16,
                "absentCount": 5,
                "attendedLearningTime": 32,
                "absenceHours": 10,
                "actualLearningTime": 42,
                "attendanceRatePercent": 76,
                "noPhysicalClass": False,
            },
            {
                "courseId": "4",
                "courseCode": "CST000",
                "courseName": "Barred Course",
                "termId": "2026/09",
                "attendedCount": 10,
                "absentCount": 8,
                "attendedLearningTime": 20,
                "absenceHours": 16,
                "actualLearningTime": 36,
                "attendanceRatePercent": 56,
                "noPhysicalClass": False,
            },
        ]
        # Remaining upcoming classes for each course
        semester_classes = (
            # MAT315: 5 x 2h = 10h remaining -> total 56h, max absent 11.2h, buffer 3.2h -> 1 skip left
            [{"courseId": "1", "courseCode": "MAT315", "arrangeDate": f"2026-12-{20+i}", "startClassTime": "13:00", "endClassTime": "15:00", "studentCourseSign": "0"} for i in range(5)]
            # AIT103: mixed [1h, 2h, 2h, 1h, 2h] = 8h remaining -> total 42h, max absent 8.4h, buffer 3.4h -> 1-2 skips
            + [
                {"courseId": "2", "courseCode": "AIT103", "arrangeDate": "2026-12-20", "startClassTime": "09:00", "endClassTime": "10:00", "studentCourseSign": "0"},
                {"courseId": "2", "courseCode": "AIT103", "arrangeDate": "2026-12-21", "startClassTime": "09:00", "endClassTime": "11:00", "studentCourseSign": "0"},
                {"courseId": "2", "courseCode": "AIT103", "arrangeDate": "2026-12-22", "startClassTime": "09:00", "endClassTime": "11:00", "studentCourseSign": "0"},
                {"courseId": "2", "courseCode": "AIT103", "arrangeDate": "2026-12-23", "startClassTime": "09:00", "endClassTime": "10:00", "studentCourseSign": "0"},
                {"courseId": "2", "courseCode": "AIT103", "arrangeDate": "2026-12-24", "startClassTime": "09:00", "endClassTime": "11:00", "studentCourseSign": "0"},
            ]
            # CST100: 5 x 2h = 10h remaining -> total 52h, max absent 10.4h, buffer 0.4h (< 2h) -> 0 skips left!
            + [{"courseId": "3", "courseCode": "CST100", "arrangeDate": f"2026-12-{20+i}", "startClassTime": "10:00", "endClassTime": "12:00", "studentCourseSign": "0"} for i in range(5)]
            # CST000: 2 x 2h = 4h remaining -> total 40h, max absent 8h, already 16h absent -> Below 80%
            + [{"courseId": "4", "courseCode": "CST000", "arrangeDate": f"2026-12-{20+i}", "startClassTime": "10:00", "endClassTime": "12:00", "studentCourseSign": "0"} for i in range(2)]
        )

        summary = compute_attendance_summary(
            course_records,
            semester_classes,
            semester_id="2026/09",
            today_iso="2026-12-16",
            now_hhmm="16:00",
        )
        by_code = {c["courseCode"]: c for c in summary["courses"]}
        self.assertEqual(by_code["MAT315"]["ratePercent"], 83)
        self.assertEqual(by_code["MAT315"]["skipLabel"], "1 skip left")
        self.assertEqual(by_code["MAT315"]["skipTone"], "warn")
        self.assertEqual(by_code["MAT315"]["skipBreakdown"], "")
        self.assertNotIn("(", by_code["MAT315"]["meta"])
        self.assertAlmostEqual(by_code["MAT315"]["safeSkipHours"], 3.2, places=1)

        self.assertEqual(by_code["AIT103"]["skipLabel"], "1–2 skips")
        self.assertEqual(by_code["AIT103"]["safeSkipMin"], 1)
        self.assertEqual(by_code["AIT103"]["safeSkipMax"], 2)
        self.assertEqual(by_code["AIT103"]["skipBreakdown"], "1×2h or 2×1h")
        self.assertIn("3.4h buffer (1×2h or 2×1h)", by_code["AIT103"]["meta"])

        # Short-session-only case (safeMin == 0, safeMax == 1 -> "1×1h only")
        short_only = compute_attendance_summary(
            [{"courseId": "9", "courseCode": "AIT103", "courseName": "Intro AI", "attendedCount": 14, "absentCount": 3, "attendedLearningTime": 26.5, "absenceHours": 5.5, "actualLearningTime": 32.0, "attendanceRatePercent": 83, "noPhysicalClass": False}],
            [
                {"courseId": "9", "courseCode": "AIT103", "arrangeDate": "2026-12-20", "startClassTime": "10:00", "endClassTime": "12:00", "studentCourseSign": "0"},
                {"courseId": "9", "courseCode": "AIT103", "arrangeDate": "2026-12-21", "startClassTime": "10:00", "endClassTime": "11:00", "studentCourseSign": "0"},
            ],
            semester_id="2026/09",
            today_iso="2026-12-16",
            now_hhmm="16:00",
        )
        self.assertEqual(short_only["courses"][0]["skipLabel"], "1.5h left")
        self.assertEqual(short_only["courses"][0]["skipBreakdown"], "1×1h only")
        self.assertIn("1.5h buffer (1×1h only)", short_only["courses"][0]["meta"])

        self.assertEqual(by_code["CST100"]["skipLabel"], "0 skips left")
        self.assertEqual(by_code["CST100"]["skipTone"], "danger")

        self.assertEqual(by_code["CST000"]["skipLabel"], "Below 80%")
        self.assertEqual(by_code["CST000"]["skipTone"], "danger")
        # Riskiest courses sorted first (0 skips / Below 80% before 1 skip)
        self.assertIn(summary["courses"][0]["courseCode"], ("CST000", "CST100"))

        # Fallback when queryStudentCourse returns empty uses semester_classes directly
        fb_classes = [
            {"courseCode": "MAT203", "courseName": "Stats", "arrangeDate": "2026-12-01", "startClassTime": "10:00", "endClassTime": "12:00", "settingId": "s1", "attendanceStatus": "1", "studentCourseSign": "2"},
            {"courseCode": "MAT203", "courseName": "Stats", "arrangeDate": "2026-12-08", "startClassTime": "10:00", "endClassTime": "12:00", "settingId": "s2", "attendanceStatus": "0", "studentCourseSign": "2"},
            {"courseCode": "MAT203", "courseName": "Stats", "arrangeDate": "2026-12-22", "startClassTime": "10:00", "endClassTime": "12:00", "studentCourseSign": "0"},
        ]
        fb = compute_attendance_summary([], fb_classes, semester_id="2026/09", today_iso="2026-12-16", now_hhmm="16:00")
        self.assertEqual(fb["courses"][0]["ratePercent"], 50)
        self.assertEqual(fb["courses"][0]["absentCount"], 1)

        # DesktopController load_stats caches and refreshes on demand
        stats_calls = []
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            fetch_stats_fn=lambda u, p, **_kw: (stats_calls.append(u) or dict(summary, session={"tok": 1})),
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            enable_background_threads=False,
        )
        ctrl.handle_action({"action": "load_stats"})
        deadline = time.time() + 3.0
        while time.time() < deadline and (ctrl.get_state()["view"].get("screen") != "stats" or ctrl.get_state()["view"].get("loading")):
            time.sleep(0.02)
        st = ctrl.get_state()["view"]
        self.assertEqual(st["screen"], "stats")
        self.assertEqual(len(st["courses"]), 4)
        self.assertEqual(len(stats_calls), 1)
        # Second load without forceRefresh serves cache
        ctrl.handle_action({"action": "load_stats", "forceRefresh": False})
        self.assertEqual(len(stats_calls), 1)
        # forceRefresh refetches
        ctrl.handle_action({"action": "load_stats", "forceRefresh": True})
        deadline = time.time() + 3.0
        while time.time() < deadline and len(stats_calls) < 2:
            time.sleep(0.02)
        self.assertEqual(len(stats_calls), 2)

    def test_academic_calendar_holidays_and_ios_stats_parity(self):
        from xmum_attendance.client import get_date_calendar_info, parse_academic_calendar
        from xmum_attendance.desktop_bridge import DesktopController

        rows = [
            {
                "week": 12,
                "isCurrentWeek": "1",
                "yearMonth": "2026-12",
                "sunday": "13",
                "monday": "14",
                "tuesday": "15",
                "wednesday": "16",
                "thursday": "17",
                "friday": "18",
                "saturday": "19",
                "thursFestivalName": "XMUM Founder Day",
            },
            {
                "week": 13,
                "isCurrentWeek": "0",
                "yearMonth": "2026-12",
                "friday": "25",
            },
        ]
        cal = parse_academic_calendar(rows, semester_id="2026/09", today_iso="2026-12-16")
        self.assertEqual(cal["currentWeek"], 12)
        self.assertEqual(cal["totalWeeks"], 13)
        self.assertEqual(get_date_calendar_info("2026-12-16", cal)["weekLabel"], "W12")
        # Portal festival name takes priority
        self.assertEqual(get_date_calendar_info("2026-12-17", cal)["holiday"], "XMUM Founder Day")
        # Built-in Malaysia/Selangor holiday fallback works when portal leaves festival blank
        dec25 = get_date_calendar_info("2026-12-25", cal)
        self.assertEqual(dec25["weekLabel"], "W13")
        self.assertEqual(dec25["holiday"], "Christmas Day")
        # Fallback to class row week when calendar cache not yet loaded
        self.assertEqual(get_date_calendar_info("2026-12-16", None, [{"week": "12"}])["weekLabel"], "W12")

        # DesktopController propagates weekLabel and holiday on schedule views
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            fetch_date_fn=lambda u, p, date_iso=None, **_kw: {
                "status": "status_only",
                "date_iso": date_iso,
                "semester_id": "2026/09",
                "classes": [],
                "session": {"tok": 1},
            },
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            enable_background_threads=False,
        )
        ctrl._calendar_cache = cal
        ctrl._schedule_cache["2026-12-25"] = {"date_iso": "2026-12-25", "classes": [], "semester_id": "2026/09", "session": {"tok": 1}}
        info_25 = ctrl._date_cal_meta("2026-12-25")
        self.assertEqual(info_25["weekLabel"], "W13")
        self.assertEqual(info_25["holiday"], "Christmas Day")

        # Verify iOS Scriptable JS parity for calendar + stats via Node when available
        node_bin = shutil.which("node")
        if node_bin:
            script_path = Path(__file__).resolve().parent.parent / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            js_test = r"""
const mod = require(process.argv[1]);
const cal = mod.parseAcademicCalendar(
  [{ week: 12, isCurrentWeek: "1", yearMonth: "2026-12", wednesday: "16", thursday: "17", thursFestivalName: "XMUM Day" }, { week: 13, yearMonth: "2026-12", friday: "25" }],
  { semesterId: "2026/09", todayISO: "2026-12-16" }
);
const d16 = mod.getDateCalendarInfo("2026-12-16", cal);
const d17 = mod.getDateCalendarInfo("2026-12-17", cal);
const d25 = mod.getDateCalendarInfo("2026-12-25", cal);
if (d16.weekLabel !== "W12" || d17.holiday !== "XMUM Day" || d25.weekLabel !== "W13" || d25.holiday !== "Christmas Day") {
  throw new Error("Calendar mismatch: " + JSON.stringify({ d16, d17, d25 }));
}
const sum = mod.computeAttendanceSummary(
  [
    { courseId: "1", courseCode: "MAT315", courseName: "Time Series", attendedCount: 19, absentCount: 4, attendedLearningTime: 38, absenceHours: 8, actualLearningTime: 46, attendanceRatePercent: 83, noPhysicalClass: false },
    { courseId: "2", courseCode: "AIT103", courseName: "Intro AI", attendedCount: 14, absentCount: 3, attendedLearningTime: 29, absenceHours: 5, actualLearningTime: 34, attendanceRatePercent: 85, noPhysicalClass: false }
  ],
  [
    ...[0,1,2,3,4].map((i) => ({ courseId: "1", courseCode: "MAT315", arrangeDate: "2026-12-" + (20 + i), startClassTime: "13:00", endClassTime: "15:00", studentCourseSign: "0" })),
    { courseId: "2", courseCode: "AIT103", arrangeDate: "2026-12-20", startClassTime: "10:00", endClassTime: "11:00", studentCourseSign: "0" },
    { courseId: "2", courseCode: "AIT103", arrangeDate: "2026-12-21", startClassTime: "10:00", endClassTime: "12:00", studentCourseSign: "0" },
    { courseId: "2", courseCode: "AIT103", arrangeDate: "2026-12-22", startClassTime: "10:00", endClassTime: "12:00", studentCourseSign: "0" },
    { courseId: "2", courseCode: "AIT103", arrangeDate: "2026-12-23", startClassTime: "10:00", endClassTime: "11:00", studentCourseSign: "0" },
    { courseId: "2", courseCode: "AIT103", arrangeDate: "2026-12-24", startClassTime: "10:00", endClassTime: "12:00", studentCourseSign: "0" }
  ],
  { semesterId: "2026/09", todayISO: "2026-12-16", nowHHMM: "16:00" }
);
const byCode = Object.fromEntries(sum.courses.map((c) => [c.courseCode, c]));
if (byCode.MAT315.skipLabel !== "1 skip left" || byCode.AIT103.skipLabel !== "1–2 skips" || byCode.AIT103.skipBreakdown !== "1×2h or 2×1h" || !byCode.AIT103.meta.includes("3.4h buffer (1×2h or 2×1h)")) {
  throw new Error("Stats mismatch: " + JSON.stringify(sum));
}
console.log("IOS_PARITY_OK");
"""
            proc = subprocess.run([node_bin, "-e", js_test, str(script_path)], capture_output=True, text=True, check=True)
            self.assertIn("IOS_PARITY_OK", proc.stdout)

    def test_http_keepalive_gzip_and_desktop_cache_prewarm(self):
        import gzip
        import http.server
        from xmum_attendance.client import HttpTransport, build_ssl_context, parse_academic_calendar
        from xmum_attendance.desktop_bridge import DesktopController

        # 1. SSLContext is singleton-cached
        self.assertIs(build_ssl_context(), build_ssl_context())

        # 2. HttpTransport reuses HTTP/1.1 keep-alive connection and decompresses gzip
        conn_ids = set()

        class _GzipHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                conn_ids.add(id(self.connection))
                payload = gzip.compress(b'{"ok":true,"n":1}')
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(payload)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GzipHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        tr = HttpTransport(timeout=5.0)
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/ping"
            st1, _, b1 = tr.request(url)
            st2, _, b2 = tr.request(url)
            self.assertEqual((st1, st2), (200, 200))
            self.assertEqual(json.loads(b1.decode()), {"ok": True, "n": 1})
            self.assertEqual(json.loads(b2.decode()), {"ok": True, "n": 1})
            self.assertEqual(len(conn_ids), 1)
        finally:
            tr.close()
            srv.shutdown()
            srv.server_close()

        # 3. DesktopController get_state() uses cached account metadata (no repeated Keychain calls)
        cred_calls = []
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: (cred_calls.append(1) or ("CST2309001", "pw")),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            enable_background_threads=False,
        )
        initial_calls = len(cred_calls)
        for _ in range(10):
            s = ctrl.get_state()
            self.assertEqual(s["activeUser"], "CST2309001")
        self.assertEqual(len(cred_calls), initial_calls)

        # 4. Semester class indexing populates non-today days and empty holiday days without touching today
        cal = parse_academic_calendar(
            [{"week": 13, "yearMonth": "2026-12", "thursday": "24", "friday": "25"}],
            semester_id="2026/09",
            today_iso="2026-12-16",
        )
        sem_rows = [{"arrangeDate": "2026-12-24", "courseCode": "MAT203", "startClassTime": "10:00", "endClassTime": "12:00"}]
        with mock.patch("xmum_attendance.desktop_bridge.get_kl_now", return_value=("2026-12-16", "10:00", 2026, 12)):
            with ctrl._cond:
                ctrl._calendar_cache = cal
                ctrl._index_semester_classes_locked(sem_rows, calendar=cal)
        self.assertEqual(len(ctrl._schedule_cache["2026-12-24"]["classes"]), 1)
        self.assertEqual(ctrl._schedule_cache["2026-12-25"]["classes"], [])

    def test_desktop_update_smooth_progress_and_persistent_banner(self):
        from unittest import mock
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.updater import _download_file

        # 1. desktop.html uses persistent DOM patching (never wipes top-stack innerHTML) and smooth motion elements
        root = Path(__file__).resolve().parent.parent
        html_src = (root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        self.assertNotIn("elTopStack.innerHTML", html_src)
        for token in (
            "patchUpdateBanner",
            "tickUpdProgress",
            "upd-ring-arc",
            "update-progress-drawer",
            "upd-sheen",
            "upd-check-path",
            "dismissUpdateBannerSmooth",
        ):
            self.assertIn(token, html_src)

        # 2. _download_file emits deduplicated on_progress strings and structured on_detail telemetry
        chunks = [b"x" * 65536 for _ in range(8)]
        total_len = sum(len(c) for c in chunks)

        class _FakeResp:
            headers = {"Content-Length": str(total_len)}

            def __init__(self):
                self._idx = 0

            def read(self, _n=65536):
                if self._idx >= len(chunks):
                    return b""
                out = chunks[self._idx]
                self._idx += 1
                return out

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        class _FakeOpener:
            def open(self, _req, timeout=60.0):
                return _FakeResp()

        prog_msgs = []
        detail_events = []
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "XMUM-Attendance-macOS.dmg"
            with mock.patch("xmum_attendance.updater.urllib.request.build_opener", return_value=_FakeOpener()):
                _download_file(
                    "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.4/XMUM-Attendance-macOS.dmg",
                    dest,
                    on_progress=prog_msgs.append,
                    on_detail=detail_events.append,
                )
            self.assertEqual(dest.stat().st_size, total_len)

        self.assertEqual(len(prog_msgs), len(set(prog_msgs)))
        self.assertTrue(prog_msgs[-1].endswith("100%"))
        self.assertGreaterEqual(len(detail_events), 2)
        self.assertEqual(detail_events[0]["phase"], "downloading")
        self.assertEqual(detail_events[-1]["progress"], 1.0)
        self.assertEqual(detail_events[-1]["downloadedBytes"], total_len)
        self.assertEqual(detail_events[-1]["totalBytes"], total_len)
        self.assertFalse(detail_events[-1]["indeterminate"])

        # 3. DesktopController structured on_detail progress, double-click guard, and restarting handoff
        release_evt = threading.Event()
        entered_evt = threading.Event()
        apply_calls = []

        def structured_apply(info, on_progress=None, on_detail=None):
            apply_calls.append(info["version"])
            entered_evt.set()
            if on_detail:
                on_detail({"phase": "connecting", "progress": 0.0, "indeterminate": True, "message": "Connecting to GitHub…"})
                on_detail({
                    "phase": "downloading",
                    "progress": 0.5,
                    "downloadedBytes": 12 * 1024 * 1024,
                    "totalBytes": 24 * 1024 * 1024,
                    "speedBps": 4 * 1024 * 1024,
                    "indeterminate": False,
                })
            release_evt.wait(timeout=3.0)
            if on_detail:
                on_detail({"phase": "installing", "progress": 1.0, "indeterminate": True, "message": "Installing Attendance.app…"})
            return {"status": "restarting", "message": "Update ready — restarting Attendance…"}

        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            update_check_fn=lambda current_version="": {
                "version": "1.9.4",
                "tag": "v1.9.4",
                "asset_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.4/XMUM-Attendance-macOS.dmg",
            },
            update_apply_fn=structured_apply,
            enable_background_threads=False,
        )
        ctrl._poll_updates_bg()
        u0 = ctrl.get_state()["update"]
        self.assertEqual((u0["version"], u0["state"], u0["phase"]), ("1.9.4", "ready", "ready"))

        self.assertTrue(ctrl.handle_action({"action": "apply_update"})["ok"])
        self.assertTrue(entered_evt.wait(timeout=2.0))
        # Second click while updating is ignored
        self.assertTrue(ctrl.handle_action({"action": "apply_update"})["ok"])
        self.assertEqual(len(apply_calls), 1)

        deadline = time.time() + 2.0
        u_dl = {}
        while time.time() < deadline:
            u_dl = ctrl.get_state()["update"]
            if u_dl.get("phase") == "downloading":
                break
            time.sleep(0.01)
        self.assertEqual(u_dl["phase"], "downloading")
        self.assertAlmostEqual(u_dl["progress"], 0.5, places=2)
        self.assertIn("12.0 MB / 24.0 MB", u_dl["note"])
        self.assertIn("4.0 MB/s", u_dl["note"])

        release_evt.set()
        deadline = time.time() + 2.0
        u_end = {}
        while time.time() < deadline:
            u_end = ctrl.get_state()["update"]
            if u_end.get("state") == "restarting":
                break
            time.sleep(0.01)
        self.assertEqual((u_end["state"], u_end["phase"], u_end["progress"]), ("restarting", "restarting", 1.0))

        # 4. Legacy on_progress-only callable + error + dismiss_update compatibility
        fail_once = [True]

        def legacy_apply(info, on_progress=None):
            if on_progress:
                on_progress("Downloading update... 42%")
            if fail_once[0]:
                fail_once[0] = False
                raise RuntimeError("Network interrupted")
            if on_progress:
                on_progress("Installing macOS update...")
            return {"status": "updated_git", "message": "Updated! Reopen Attendance."}

        ctrl2 = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            update_check_fn=lambda current_version="": {"version": "1.9.4", "tag": "v1.9.4"},
            update_apply_fn=legacy_apply,
            enable_background_threads=False,
        )
        ctrl2._poll_updates_bg()
        ctrl2.handle_action({"action": "apply_update"})
        deadline = time.time() + 2.0
        u_err = {}
        while time.time() < deadline:
            u_err = ctrl2.get_state()["update"]
            if u_err.get("state") == "error":
                break
            time.sleep(0.01)
        self.assertEqual((u_err["state"], u_err["phase"]), ("error", "error"))
        self.assertIn("Network interrupted", u_err["note"])

        # Retry succeeds
        ctrl2.handle_action({"action": "apply_update"})
        deadline = time.time() + 2.0
        u_done = {}
        while time.time() < deadline:
            u_done = ctrl2.get_state()["update"]
            if u_done.get("state") == "done":
                break
            time.sleep(0.01)
        self.assertEqual((u_done["state"], u_done["phase"], u_done["progress"]), ("done", "done", 1.0))

        ctrl2.handle_action({"action": "dismiss_update"})
        self.assertIsNone(ctrl2.get_state()["update"])

    def test_wifi_adaptive_polling_backoff_and_visibility_pause(self):
        from xmum_attendance.desktop_bridge import DesktopController, _compute_wifi_poll_interval

        # Adaptive intervals: CoreWLAN campus = 10s, redacted/Windows campus = 20s, off-campus/none = 30s
        self.assertEqual(
            _compute_wifi_poll_interval({"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:ff", "redacted": False}, platform="darwin"),
            10.0,
        )
        self.assertEqual(
            _compute_wifi_poll_interval({"ssid": "Student-5G", "bssid": "", "redacted": True}, platform="darwin"),
            20.0,
        )
        self.assertEqual(
            _compute_wifi_poll_interval({"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:ff"}, platform="win32"),
            20.0,
        )
        self.assertEqual(
            _compute_wifi_poll_interval({"ssid": "HomeWiFi", "bssid": "11:22:33:44:55:66"}, platform="darwin"),
            30.0,
        )
        self.assertEqual(_compute_wifi_poll_interval({}, platform="darwin"), 30.0)

        # Visibility pause blocks Wi-Fi loop with 0 polls while hidden, then refreshes immediately on restore
        poll_hits = []
        hit_evt = threading.Event()

        def fake_wifi():
            poll_hits.append(time.monotonic())
            hit_evt.set()
            return {"ssid": "HomeWiFi", "bssid": ""}

        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            wifi_info_fn=fake_wifi,
            enable_background_threads=False,
        )
        ctrl.handle_action({"action": "set_visibility", "visible": False})
        t = threading.Thread(target=ctrl._wifi_chip_loop, daemon=True)
        t.start()
        try:
            # Stays completely paused while hidden
            self.assertFalse(hit_evt.wait(timeout=0.12))
            self.assertEqual(len(poll_hits), 0)

            # Restoring visibility immediately wakes and polls once
            ctrl.handle_action({"action": "set_visibility", "visible": True})
            self.assertTrue(hit_evt.wait(timeout=1.0))
            self.assertEqual(len(poll_hits), 1)
        finally:
            ctrl.shutdown()
            t.join(timeout=1.0)
        self.assertFalse(t.is_alive())

    def test_offline_schedule_cache_today_jump_and_zero_poll_wifi_observer(self):
        from xmum_attendance.client import get_kl_now, offset_date_iso
        from xmum_attendance.credentials import clear_schedule_cache, load_schedule_cache, save_schedule_cache
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.room_ap import MacOSWifiObserver

        # 1. desktop.html includes Quick Today jump pill and visibility pause wiring
        root = Path(__file__).resolve().parent.parent
        html_src = (root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        for token in ("today-jump-btn", "data-jump-today", "visibilitychange", "set_visibility"):
            self.assertIn(token, html_src)

        # 2. Offline schedule cache persists sanitized classes/stats/calendar with zero secrets and respects TTL
        today_iso = get_kl_now()[0]
        tomorrow_iso = offset_date_iso(today_iso, 1)
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "schedule-cache.json"
            save_schedule_cache(
                "CST2309001",
                {
                    "semesterId": "2026/09",
                    "days": {
                        today_iso: [
                            {
                                "arrangeDate": today_iso,
                                "courseCode": "AIT103",
                                "courseName": "Intro AI",
                                "roomName": "A1#205",
                                "startClassTime": "14:00",
                                "endClassTime": "16:00",
                                "settingId": "s_today",
                                "studentCourseSign": "0",
                                "secretToken": "MUST_NOT_BE_SAVED",
                            }
                        ],
                        tomorrow_iso: [
                            {
                                "arrangeDate": tomorrow_iso,
                                "courseCode": "MAT203",
                                "courseName": "Statistics",
                                "roomName": "A4#G10",
                                "startClassTime": "10:00",
                                "endClassTime": "12:00",
                                "studentCourseSign": "0",
                            }
                        ],
                    },
                    "calendar": {"currentWeek": 12, "weeksByDate": {today_iso: 12, tomorrow_iso: 12}},
                    "stats": {
                        "semesterId": "2026/09",
                        "thresholdPercent": 80,
                        "overallRatePercent": 91,
                        "atRiskCount": 0,
                        "courses": [],
                    },
                },
                cache_path=cache_file,
                now_ts=1_700_000_000,
            )
            raw_txt = cache_file.read_text(encoding="utf-8")
            self.assertNotIn("MUST_NOT_BE_SAVED", raw_txt)
            loaded = load_schedule_cache("CST2309001", cache_path=cache_file, now_ts=1_700_000_100)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["days"][today_iso][0]["roomName"], "A1#205")
            # Expired beyond 21 days returns None
            self.assertIsNone(load_schedule_cache("CST2309001", cache_path=cache_file, now_ts=1_700_000_000 + 25 * 86400))

            # 3. DesktopController hydrates offline cache and falls back to cached Today + instant Tomorrow/Stats offline
            def offline_runner(_u, _p, **_kw):
                raise RuntimeError("No internet connection")

            args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False)
            ctrl = DesktopController(
                args,
                checkin_runner=offline_runner,
                fetch_date_fn=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("Offline")),
                fetch_stats_fn=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("Offline")),
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
                save_prefs_fn=lambda _p: None,
                load_schedule_cache_fn=lambda u: load_schedule_cache(u, cache_path=cache_file, now_ts=1_700_000_100),
                save_schedule_cache_fn=lambda u, s: save_schedule_cache(u, s, cache_path=cache_file, now_ts=1_700_000_200),
                clear_schedule_cache_fn=lambda u=None: clear_schedule_cache(u, cache_path=cache_file),
                enable_background_threads=False,
            )
            ctrl.start()
            deadline = time.time() + 2.0
            st = {}
            while time.time() < deadline:
                st = ctrl.get_state()
                if st["view"].get("screen") == "today":
                    break
                time.sleep(0.01)
            self.assertEqual(st["view"]["screen"], "today")
            self.assertEqual(st["view"]["kind"], "offline_cached")
            self.assertTrue(st["view"]["offline"])
            self.assertEqual(st["view"]["classes"][0]["roomName"], "A1#205")
            self.assertFalse(st["view"]["classes"][0]["canCheckin"])

            # Switching to Tomorrow and Stats works instantaneously offline
            ctrl.handle_action({"action": "load_day", "dayKey": "tomorrow"})
            st_tmr = ctrl.get_state()
            self.assertEqual(st_tmr["view"]["screen"], "schedule")
            self.assertEqual(st_tmr["view"]["classes"][0]["courseCode"], "MAT203")

            ctrl.handle_action({"action": "load_stats", "forceRefresh": False})
            st_stats = ctrl.get_state()
            self.assertEqual(st_stats["view"]["screen"], "stats")
            self.assertEqual(st_stats["view"]["overallRatePercent"], 91)

            clear_schedule_cache("CST2309001", cache_path=cache_file)
            self.assertIsNone(load_schedule_cache("CST2309001", cache_path=cache_file, now_ts=1_700_000_100))

        # 4. Zero-poll event-driven Wi-Fi observer wakes only on OS event, never polls periodically
        obs_holder = []
        poll_count = []
        first_poll = threading.Event()
        second_poll = threading.Event()

        class _FakeObserver:
            def __init__(self, on_change):
                self.on_change = on_change
                self.stopped = False
                obs_holder.append(self)

            def start(self):
                return True

            def stop(self):
                self.stopped = True

        def counting_wifi():
            poll_count.append(1)
            if len(poll_count) == 1:
                first_poll.set()
            elif len(poll_count) >= 2:
                second_poll.set()
            return {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:ff"}

        args2 = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl_ev = DesktopController(
            args2,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            wifi_info_fn=counting_wifi,
            wifi_observer_cls=_FakeObserver,
            enable_background_threads=False,
        )
        t_ev = threading.Thread(target=ctrl_ev._wifi_chip_loop, daemon=True)
        t_ev.start()
        try:
            self.assertTrue(first_poll.wait(timeout=1.5))
            # Zero periodic polls while idle
            self.assertFalse(second_poll.wait(timeout=0.2))
            self.assertEqual(len(poll_count), 1)
            # Pushing a single OS event wakes it up cleanly after debounce
            obs_holder[0].on_change()
            self.assertTrue(second_poll.wait(timeout=1.5))
            self.assertEqual(len(poll_count), 2)
        finally:
            ctrl_ev.shutdown()
            t_ev.join(timeout=1.5)
        self.assertTrue(obs_holder[0].stopped)

        # 5. On macOS, verify real SCDynamicStore MacOSWifiObserver starts and stops cleanly
        if sys.platform == "darwin":
            real_obs = MacOSWifiObserver(lambda: None)
            self.assertTrue(real_obs.start())
            real_obs.stop()
            self.assertFalse(real_obs._thread.is_alive())

    def test_srun_captive_portal_and_same_ssid_pinning(self):
        from unittest import mock
        import urllib.parse
        from xmum_attendance.srun import (
            ensure_srun_portal_login,
            is_enterprise_campus_ssid,
            is_open_campus_ssid,
            srun_chksum,
            srun_encode_info,
            srun_hmd5,
        )
        from xmum_attendance.wifi import (
            build_windows_open_profile_xml,
            ensure_campus_wifi,
            select_best_visible_room_ap,
        )
        import xmum_attendance.app as app_mod

        # 1. Open vs Enterprise SSID classification + Windows Open profile XML
        self.assertTrue(is_open_campus_ssid("Student"))
        self.assertTrue(is_open_campus_ssid("student"))
        self.assertFalse(is_open_campus_ssid("Student-5G"))
        self.assertTrue(is_enterprise_campus_ssid("Student-5G"))
        self.assertFalse(is_enterprise_campus_ssid("Student"))
        open_xml = build_windows_open_profile_xml("Student")
        self.assertIn("<authentication>open</authentication>", open_xml)
        self.assertIn("<useOneX>false</useOneX>", open_xml)

        # 2. Exact Srun3000 crypto vectors (verified byte-for-byte against live srun.xmu.edu.my Portal.js)
        tok = "6a8f12c9e0b74123a4567890bcdef01234567890abcdef1234567890abcdef12"
        hmd5 = srun_hmd5("Test@Pass123!", tok)
        info = srun_encode_info(username="DSC2502221", password="Test@Pass123!", ip="10.72.213.103", token=tok, ac_id="2")
        chk = srun_chksum(token=tok, username="DSC2502221", hmd5=hmd5, ac_id="2", ip="10.72.213.103", info=info)
        self.assertTrue(info.startswith("{SRBX1}2HJt//x55gBwcT9N2yP0Utb758zZHZPZ6"))
        self.assertTrue(chk.startswith("7d1d9b30fd4dbf51"))

        # 3. Srun portal auto-login, already-online shortcut, and different-student logout->login
        srun_calls = []
        state = {"online": True, "user": "CST2309001", "ip": "10.72.213.103"}

        def fake_srun_get(url: str, _timeout: float) -> str:
            parsed = urllib.parse.urlsplit(url)
            q = urllib.parse.parse_qs(parsed.query)
            cb = q["callback"][0]
            srun_calls.append((parsed.path, {k: v[0] for k, v in q.items() if k not in ("callback", "_")}))
            if parsed.path == "/cgi-bin/rad_user_info":
                if state["online"]:
                    return f"{cb}({json.dumps({'error': 'ok', 'user_name': state['user'], 'online_ip': state['ip']})})"
                return f"{cb}({json.dumps({'error': 'not_online_error', 'client_ip': state['ip']})})"
            if parsed.path == "/cgi-bin/get_challenge":
                return f"{cb}({json.dumps({'error': 'ok', 'challenge': tok, 'client_ip': state['ip']})})"
            if parsed.path == "/cgi-bin/srun_portal":
                act = q.get("action", [""])[0]
                if act == "logout":
                    state["online"] = False
                    state["user"] = ""
                    return f"{cb}({json.dumps({'error': 'ok', 'res': 'ok'})})"
                if act == "login":
                    if q.get("username", [""])[0] == "BADUSER":
                        return f"{cb}({json.dumps({'error': 'login_error', 'ecode': 'E2901', 'error_msg': 'E2901: (Third party 1)LDAP password verification error.'})})"
                    if state["online"]:
                        return f"{cb}({json.dumps({'error': 'ok', 'suc_msg': 'ip_already_online_error', 'client_ip': state['ip']})})"
                    state["online"] = True
                    state["user"] = q["username"][0]
                    return f"{cb}({json.dumps({'error': 'ok', 'res': 'ok', 'suc_msg': 'login_ok', 'username': state['user'], 'client_ip': state['ip']})})"
            return f"{cb}({{}})"

        # Wrong Wi-Fi/LDAP password while another student is online must NEVER call logout and drop working Wi-Fi
        res_bad_online = ensure_srun_portal_login("BADUSER", "wrong", get_fn=fake_srun_get, sleep_fn=lambda _: None)
        self.assertFalse(res_bad_online["ok"])
        self.assertTrue(res_bad_online["auth_failed"])
        self.assertTrue(state["online"], "must preserve active Wi-Fi session on LDAP auth error")
        self.assertEqual(state["user"], "CST2309001")
        self.assertNotIn("logout", [q.get("action") for _, q in srun_calls])

        # Different student with valid credentials -> verifies creds, logs out CST2309001, then logs in DSC2502221
        srun_calls.clear()
        res_sw = ensure_srun_portal_login("DSC2502221", "pw", get_fn=fake_srun_get, sleep_fn=lambda _: None)
        self.assertTrue(res_sw["ok"])
        self.assertTrue(res_sw["reauthenticated"])
        self.assertEqual(state["user"], "DSC2502221")
        actions_seen = [q.get("action") for _, q in srun_calls if q.get("action")]
        self.assertEqual(actions_seen, ["login", "logout", "login"])
        logout_call = next(q for _, q in srun_calls if q.get("action") == "logout")
        self.assertEqual(logout_call["username"], "CST2309001")

        # Already logged in as same student -> short-circuits with 1 info call
        srun_calls.clear()
        res_same = ensure_srun_portal_login("DSC2502221", "pw", get_fn=fake_srun_get, sleep_fn=lambda _: None)
        self.assertTrue(res_same["ok"])
        self.assertTrue(res_same["already_online"])
        self.assertEqual(len(srun_calls), 1)

        # Auth error surfaces auth_failed=True cleanly
        state["online"] = False
        res_bad = ensure_srun_portal_login("BADUSER", "wrong", get_fn=fake_srun_get, sleep_fn=lambda _: None)
        self.assertFalse(res_bad["ok"])
        self.assertTrue(res_bad["auth_failed"])

        # 4. Strict SSID pinning: Student stays on Student (runs Srun, never touches Student-5G or 802.1X)
        srun_seen = []
        targeted_cands = []
        mac_cmds = []

        def mock_mac_both(cmd):
            mac_cmds.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tStudent-5G\n\tStudent\n", ""
            if cmd == ["ipconfig", "getifaddr", "en0"]:
                return 0, "10.72.213.103\n", ""
            return 0, "", ""

        res_pin_student = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=mock_mac_both,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
            forget_and_reauth=True,
            preferred_ssid="Student",
            target_bssids=["bc:62:0e:09:fe:99"],
            wifi_username="DSC2502221",
            wifi_password="pw",
            targeted_connect_fn=lambda **kw: (
                targeted_cands.append(list(kw["candidates"]))
                or {"targeted": True, "switched": True, "refreshed": True, "ssid": "Student", "targeted_bssid": "bc:62:0e:09:fe:99", "on_campus": True, "address": "10.68.102.2"}
            ),
            srun_login_fn=lambda u, p, **kw: (srun_seen.append((u, kw.get("force_reauth"))) or {"ok": True, "srun_authenticated": True, "ip": "10.72.213.103"}),
        )
        self.assertTrue(res_pin_student["on_campus"])
        self.assertEqual(res_pin_student["ssid"], "Student")
        self.assertTrue(res_pin_student["srun_authenticated"])
        self.assertEqual(targeted_cands, [["Student"]])
        self.assertEqual(srun_seen, [("DSC2502221", True)])
        # Must NOT remove Student-5G when pinned to Student
        self.assertNotIn(["networksetup", "-removepreferredwirelessnetwork", "en0", "Student-5G"], mac_cmds)

        # 5. Strict SSID pinning: Student-5G stays on Student-5G even when Student AP has stronger RSSI
        visible_mixed = [
            {"ssid": "Student", "bssid": "aa:bb:cc:dd:ee:01", "rssi_dbm": -45},
            {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:02", "rssi_dbm": -62},
        ]
        pinned_5g = select_best_visible_room_ap(visible_mixed, ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"], candidates=["Student-5G"])
        self.assertEqual([ap["ssid"] for ap in pinned_5g], ["Student-5G"])

        win_cands = []
        res_pin_5g = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=lambda cmd: (0, "All User Profile : Student\nAll User Profile : Student-5G\n", "") if cmd[:3] == ["netsh", "wlan", "show"] else (0, "", ""),
            sleep_fn=lambda _: None,
            platform="win32",
            force_refresh=True,
            preferred_ssid="Student-5G",
            target_bssids=["aa:bb:cc:dd:ee:02"],
            targeted_connect_fn=lambda **kw: (
                win_cands.append(list(kw["candidates"]))
                or {"targeted": True, "switched": True, "ssid": "Student-5G", "on_campus": True, "address": "10.68.102.2"}
            ),
        )
        self.assertEqual(res_pin_5g["ssid"], "Student-5G")
        self.assertEqual(win_cands, [["Student-5G"]])

        # 6. app._run_checkin_with_ap_refresh forwards preferred_ssid="Student" to re-auth and refresh calls
        app_wifi_calls = []

        def fake_app_wifi(**kw):
            app_wifi_calls.append(dict(kw))
            if not kw.get("force_refresh") and not kw.get("forget_and_reauth"):
                return {"already_on_campus": True, "on_campus": True, "ssid": "Student"}
            return {"switched": True, "refreshed": True, "reauthenticated": bool(kw.get("forget_and_reauth")), "ssid": kw.get("preferred_ssid") or "Student", "on_campus": True}

        open_cls = {
            "courseCode": "AIT103",
            "roomName": "A1#201",
            "settingId": "s1",
            "studentCourseSign": "1",
            "attendanceStatus": "0",
        }
        checkin_attempts = [0]

        def fake_app_checkin(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": [open_cls], "session": {"s": 1}, "semester_id": "2026/09"}
            checkin_attempts[0] += 1
            if checkin_attempts[0] == 1:
                return {"status": "failed", "message": "Please ensure that you use your own campus ID to connect to the campus Wi-Fi (Student/Student-5G).", "classes": [open_cls]}
            return {"status": "signed_in", "results": [open_cls], "classes": [open_cls], "session": {"s": 2}, "semester_id": "2026/09"}

        with (
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_app_wifi),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_app_checkin),
            mock.patch.object(app_mod, "should_skip_wifi_refresh", return_value=(True, "ok")),
            mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "matched", "bssid": "bc:62:0e:09:fe:55"}),
            mock.patch.object(app_mod, "get_known_room_bssids", return_value=["bc:62:0e:09:fe:55"]),
        ):
            out, _ = app_mod._run_checkin_with_ap_refresh("DSC2502221", "pw", do_refresh=True, sleep_fn=lambda _: None)
        self.assertEqual(out["status"], "signed_in")
        reauth_calls = [c for c in app_wifi_calls if c.get("forget_and_reauth")]
        self.assertEqual(len(reauth_calls), 1)
        self.assertEqual(reauth_calls[0].get("preferred_ssid"), "Student")

        # 7. Dual-band same-physical-AP matching (2.4 GHz :41 <-> 5 GHz :55 on the exact same A1#201 AP)
        from xmum_attendance.room_ap import bssid_physical_ap_base, check_room_ap_match, find_room_for_bssid, is_same_physical_ap, save_local_ap_cache

        self.assertEqual(bssid_physical_ap_base("bc:62:0e:09:fe:41"), "bc:62:0e:09:fe:40")
        self.assertEqual(bssid_physical_ap_base("bc:62:0e:09:fe:55"), "bc:62:0e:09:fe:40")
        self.assertTrue(is_same_physical_ap("bc:62:0e:09:fe:41", "bc:62:0e:09:fe:55"))
        self.assertFalse(is_same_physical_ap("bc:62:0e:09:fe:41", "bc:62:0e:09:fb:f5"))

        with tempfile.TemporaryDirectory() as tmp:
            ap_cache = Path(tmp) / "room_aps.json"
            save_local_ap_cache({"A1#201": [{"roomName": "A1#201", "bssid": "bc:62:0e:09:fe:41", "ssid": "Student", "band": "2.4 GHz", "seenCount": 2}]}, cache_path=ap_cache)
            m_5g_same = check_room_ap_match("A1#201", {"bssid": "bc:62:0e:09:fe:55", "ssid": "Student", "redacted": False}, sync_enabled=False, cache_path=ap_cache)
            self.assertEqual(m_5g_same["status"], "matched")
            self.assertTrue(m_5g_same["same_physical_ap"])
            self.assertEqual(find_room_for_bssid("bc:62:0e:09:fe:55", cache_path=ap_cache), "A1#201")
            m_other_ap = check_room_ap_match("A1#201", {"bssid": "bc:62:0e:09:fb:f5", "ssid": "Student", "redacted": False}, sync_enabled=False, cache_path=ap_cache)
            self.assertEqual(m_other_ap["status"], "different_ap")

        # select_best_visible_room_ap also matches 5 GHz sibling BSSID on the same physical classroom AP
        vis_dual = [
            {"ssid": "Student", "bssid": "bc:62:0e:09:fe:55", "rssi_dbm": -51},
            {"ssid": "Student", "bssid": "bc:62:0e:09:fb:f5", "rssi_dbm": -45},
        ]
        matched_dual = select_best_visible_room_ap(vis_dual, ["bc:62:0e:09:fe:41"], candidates=["Student"])
        self.assertEqual([ap["bssid"] for ap in matched_dual], ["bc:62:0e:09:fe:55"])

    def test_auto_updater_staging_countdown_cancel_quit_and_anti_loop(self):
        import argparse
        import hashlib
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.updater import (
            can_auto_update,
            check_for_update,
            clear_auto_update_failure,
            commit_staged_update,
            record_auto_update_failure,
            should_attempt_auto_update,
        )

        # 1. can_auto_update gates strictly to writable packaged desktop installs
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "Attendance.app"
            app_dir.mkdir()
            exe_path = Path(tmp) / "XMUM-Attendance-Windows.exe"
            exe_path.write_bytes(b"MZ" + b"\x00" * 10)
            self.assertTrue(can_auto_update({"mode": "macos_app", "app_path": app_dir}))
            self.assertTrue(can_auto_update({"mode": "windows_exe", "exe_path": exe_path}))
            self.assertFalse(can_auto_update({"mode": "macos_app", "app_path": Path("/Volumes/XMUM/Attendance.app")}))
            self.assertFalse(can_auto_update({"mode": "git_checkout", "repo_dir": Path(tmp)}))
            self.assertFalse(can_auto_update({"mode": "manual"}))

            # 2. Anti-loop failure state cooldown & reset on newer release
            st_file = Path(tmp) / "updater.json"
            self.assertTrue(should_attempt_auto_update("1.9.7", state_path=st_file, now_ts=1000))
            record_auto_update_failure("1.9.7", "timeout", state_path=st_file, now_ts=1000)
            self.assertFalse(should_attempt_auto_update("1.9.7", state_path=st_file, now_ts=1500))
            # Newer version bypasses older failure immediately
            self.assertTrue(should_attempt_auto_update("1.9.8", state_path=st_file, now_ts=1500))
            # After 6h cooldown, one retry allowed; 2nd failure stops auto-retry for that version
            self.assertTrue(should_attempt_auto_update("1.9.7", state_path=st_file, now_ts=1000 + 7 * 3600))
            record_auto_update_failure("1.9.7", "timeout2", state_path=st_file, now_ts=1000 + 7 * 3600)
            self.assertFalse(should_attempt_auto_update("1.9.7", state_path=st_file, now_ts=1000 + 20 * 3600))
            clear_auto_update_failure(state_path=st_file)
            self.assertTrue(should_attempt_auto_update("1.9.7", state_path=st_file, now_ts=1000 + 20 * 3600))

            # 3. GitHub release digest (sha256:...) parsing
            fake_sha = hashlib.sha256(b"payload").hexdigest()
            upd_meta = check_for_update(
                current_version="1.9.6",
                platform="darwin",
                fetch_fn=lambda _u, _h, _t: (
                    200,
                    json.dumps(
                        {
                            "tag_name": "v1.9.7",
                            "html_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/tag/v1.9.7",
                            "assets": [
                                {
                                    "name": "XMUM-Attendance-macOS.dmg",
                                    "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.7/XMUM-Attendance-macOS.dmg",
                                    "digest": f"sha256:{fake_sha}",
                                    "size": 12345678,
                                }
                            ],
                        }
                    ).encode("utf-8"),
                ),
            )
            self.assertIsNotNone(upd_meta)
            self.assertEqual(upd_meta["asset_sha256"], fake_sha)
            self.assertEqual(upd_meta["asset_size"], 12345678)

            # 4. commit_staged_update generates atomic rollback script & respects relaunch=False vs True
            staged_app = Path(tmp) / "stage_dir" / "Attendance.app"
            staged_app.mkdir(parents=True)
            spawned_cmds = []
            with mock.patch("xmum_attendance.updater.subprocess.Popen", side_effect=lambda cmd, **kw: spawned_cmds.append(cmd)):
                r_quit = commit_staged_update(
                    {
                        "status": "staged",
                        "mode": "macos_app",
                        "version": "1.9.7",
                        "app_path": str(app_dir),
                        "staged_app": str(staged_app),
                        "tmp_dir": str(staged_app.parent),
                    },
                    relaunch=False,
                    pid=4242,
                )
            self.assertEqual(r_quit["status"], "scheduled_on_quit")
            script_no_relaunch = (staged_app.parent / "swap.sh").read_text(encoding="utf-8")
            self.assertIn("BACKUP=", script_no_relaunch)
            self.assertNotIn("open -a", script_no_relaunch)

            with mock.patch("xmum_attendance.updater.subprocess.Popen", side_effect=lambda cmd, **kw: spawned_cmds.append(cmd)):
                r_relaunch = commit_staged_update(
                    {
                        "status": "staged",
                        "mode": "macos_app",
                        "version": "1.9.7",
                        "app_path": str(app_dir),
                        "staged_app": str(staged_app),
                        "tmp_dir": str(staged_app.parent),
                    },
                    relaunch=True,
                    pid=4242,
                )
            self.assertEqual(r_relaunch["status"], "restarting")
            script_relaunch = (staged_app.parent / "swap.sh").read_text(encoding="utf-8")
            self.assertIn("open -a", script_relaunch)

            # 5. DesktopController auto-updater Flow A: stages while check-in runs, waits until check-in settles, then auto-restarts once
            args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
            checkin_started = threading.Event()
            release_checkin = threading.Event()
            stage_done = threading.Event()
            commits = []
            quits = []

            def fake_checkin(*_a, **_kw):
                checkin_started.set()
                release_checkin.wait(timeout=3.0)
                return (
                    {
                        "status": "signed_in",
                        "date_iso": "2026-12-17",
                        "classes": [{"courseCode": "AIT103", "roomName": "A1#201", "attendanceStatus": "1", "signInStatus": "1", "settingId": "s1"}],
                        "results": [{"courseCode": "AIT103", "roomName": "A1#201", "settingId": "s1"}],
                        "session": {"s": 1},
                        "semester_id": "2026/09",
                    },
                    {"skipped": True},
                )

            def fake_stage(info, on_progress=None, on_detail=None):
                if on_detail:
                    on_detail({"phase": "downloading", "progress": 1.0, "downloadedBytes": 1024, "totalBytes": 1024, "speedBps": 1024, "indeterminate": False})
                stage_done.set()
                return {"status": "staged", "mode": "macos_app", "version": info["version"], "app_path": str(app_dir), "staged_app": str(staged_app), "tmp_dir": str(staged_app.parent)}

            def fake_commit(staged, *, relaunch=True):
                commits.append({"version": staged["version"], "relaunch": relaunch})
                return {"status": "restarting" if relaunch else "scheduled_on_quit", "message": "Restarting…"}

            ctrl_a = DesktopController(
                args,
                on_quit=lambda: quits.append(True),
                checkin_runner=fake_checkin,
                fetch_calendar_fn=lambda *_a, **_kw: {},
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                update_check_fn=lambda current_version="": {
                    "version": "1.9.7",
                    "tag": "v1.9.7",
                    "asset_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.7/XMUM-Attendance-macOS.dmg",
                },
                update_stage_fn=fake_stage,
                update_commit_fn=fake_commit,
                can_auto_update_fn=lambda: True,
                updater_state_path=Path(tmp) / "st_a.json",
                auto_restart_delay=0.12,
                enable_background_threads=False,
            )
            ctrl_a.start_checkin()
            self.assertTrue(checkin_started.wait(timeout=2.0))
            ctrl_a._poll_updates_bg()
            self.assertTrue(stage_done.wait(timeout=2.0))
            # While check-in is still in flight, must hold in `staged` and NOT restart
            deadline = time.time() + 2.0
            while time.time() < deadline:
                u = ctrl_a.get_state().get("update") or {}
                if u.get("state") == "staged":
                    break
                time.sleep(0.01)
            self.assertEqual((ctrl_a.get_state()["update"] or {}).get("state"), "staged")
            self.assertEqual(len(commits), 0)

            # Release check-in -> auto-restart countdown completes -> commits once with relaunch=True
            release_checkin.set()
            deadline = time.time() + 3.0
            while time.time() < deadline and not quits:
                time.sleep(0.02)
            self.assertEqual(len(commits), 1)
            self.assertTrue(commits[0]["relaunch"])
            self.assertEqual(len(quits), 1)
            # Calling shutdown() must NOT commit a second time
            ctrl_a.shutdown()
            self.assertEqual(len(commits), 1)

            # 6. DesktopController Flow B: Cancel countdown -> installs silently on quit (relaunch=False)
            commits_b = []
            quits_b = []
            ctrl_b = DesktopController(
                args,
                on_quit=lambda: quits_b.append(True),
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                update_check_fn=lambda current_version="": {
                    "version": "1.9.7",
                    "tag": "v1.9.7",
                    "asset_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.7/XMUM-Attendance-macOS.dmg",
                },
                update_stage_fn=fake_stage,
                update_commit_fn=lambda s, relaunch=True: (commits_b.append(relaunch), {"status": "restarting" if relaunch else "scheduled_on_quit"})[1],
                can_auto_update_fn=lambda: True,
                updater_state_path=Path(tmp) / "st_b.json",
                auto_restart_delay=2.0,
                enable_background_threads=False,
            )
            # Put controller in settled today state (no open class waiting)
            with ctrl_b._cond:
                ctrl_b._view = {"screen": "today", "classes": [{"courseCode": "AIT103", "canCheckin": False}]}
            ctrl_b._poll_updates_bg()
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if (ctrl_b.get_state().get("update") or {}).get("state") == "countdown":
                    break
                time.sleep(0.01)
            self.assertEqual((ctrl_b.get_state()["update"] or {}).get("state"), "countdown")
            self.assertTrue(ctrl_b.handle_action({"action": "cancel_auto_restart"})["ok"])
            self.assertEqual((ctrl_b.get_state()["update"] or {}).get("state"), "staged")
            self.assertIn("quit", (ctrl_b.get_state()["update"] or {}).get("note", "").lower())
            self.assertEqual(len(commits_b), 0)
            self.assertEqual(len(quits_b), 0)
            # Normal quit installs silently without relaunching
            ctrl_b.shutdown()
            self.assertEqual(commits_b, [False])

            # 7. DesktopController Flow C: Auto-stage failure reverts calmly to `ready` and backs off on repeat poll
            stage_calls_c = []

            def failing_stage(*_a, **_kw):
                stage_calls_c.append(1)
                raise RuntimeError("offline")

            st_c = Path(tmp) / "st_c.json"
            ctrl_c = DesktopController(
                args,
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                update_check_fn=lambda current_version="": {
                    "version": "1.9.7",
                    "tag": "v1.9.7",
                    "asset_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.7/XMUM-Attendance-macOS.dmg",
                },
                update_stage_fn=failing_stage,
                can_auto_update_fn=lambda: True,
                updater_state_path=st_c,
                enable_background_threads=False,
            )
            ctrl_c._poll_updates_bg()
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if stage_calls_c and (ctrl_c.get_state().get("update") or {}).get("state") == "ready":
                    break
                time.sleep(0.01)
            self.assertEqual(len(stage_calls_c), 1)
            self.assertEqual((ctrl_c.get_state()["update"] or {}).get("state"), "ready")
            # Re-polling the same version respects backoff and does NOT loop auto-stage
            ctrl_c._poll_updates_bg()
            time.sleep(0.08)
            self.assertEqual(len(stage_calls_c), 1)
            ctrl_c.shutdown()

            # 8. Desktop HTML supports staged/countdown cancel & restart actions
            html_src = (Path(__file__).resolve().parent.parent / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
            self.assertIn("cancel_auto_restart", html_src)
            self.assertIn('data-phase="staged"', html_src)

            # 9. Transient DNS error ([Errno 8] nodename nor servname) retries cleanly and formats human copy
            import io
            import socket
            import urllib.error
            from xmum_attendance.updater import _download_file, format_update_error, is_transient_network_error

            dns_err = urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided, or not known"))
            self.assertTrue(is_transient_network_error(dns_err))
            friendly = format_update_error(dns_err)
            self.assertIn("Couldn't reach GitHub", friendly)
            self.assertNotIn("urlopen", friendly)

            dl_attempts = [0]
            sleeps = []

            class _FakeResp(io.BytesIO):
                headers = {"Content-Length": "11"}
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            class _FakeOpener:
                def open(self, _req, timeout=60.0):
                    dl_attempts[0] += 1
                    if dl_attempts[0] == 1:
                        raise dns_err
                    return _FakeResp(b"hello-world")

            dl_dest = Path(tmp) / "retry_dl.bin"
            dl_msgs = []
            with mock.patch("xmum_attendance.updater.urllib.request.build_opener", return_value=_FakeOpener()):
                _download_file(
                    "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v1.9.8/XMUM-Attendance-macOS.dmg",
                    dl_dest,
                    on_progress=dl_msgs.append,
                    expected_sha256=hashlib.sha256(b"hello-world").hexdigest(),
                    max_attempts=3,
                    sleep_fn=sleeps.append,
                )
            self.assertEqual(dl_attempts[0], 2)
            self.assertEqual(sleeps, [2.0])
            self.assertEqual(dl_dest.read_bytes(), b"hello-world")
            self.assertTrue(any("Waiting for Wi-Fi" in m for m in dl_msgs))

    def test_macos_move_to_apps_and_windows_start_menu_install_prompts(self):
        import argparse
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.updater import detect_install_location_prompt, install_app_to_standard_location

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / "Downloads").mkdir(parents=True)
            (fake_home / "Applications").mkdir(parents=True)
            (fake_home / "Desktop").mkdir(parents=True)
            fake_local_app = Path(tmp) / "LocalAppData"

            # 1. macOS DMG & Downloads prompt; /Applications returns None
            p_dmg = detect_install_location_prompt(
                {"mode": "macos_app", "app_path": Path("/Volumes/XMUM Attendance/Attendance.app")},
                home_dir=fake_home,
            )
            self.assertIsNotNone(p_dmg)
            self.assertEqual(p_dmg["kind"], "macos_move_apps")

            p_dl = detect_install_location_prompt(
                {"mode": "macos_app", "app_path": fake_home / "Downloads" / "Attendance.app"},
                home_dir=fake_home,
            )
            self.assertIsNotNone(p_dl)
            self.assertEqual(p_dl["kind"], "macos_move_apps")

            self.assertIsNone(
                detect_install_location_prompt(
                    {"mode": "macos_app", "app_path": Path("/Applications/Attendance.app")},
                    home_dir=fake_home,
                )
            )

            # 2. Windows Downloads prompts; LocalAppData\XMUM-Attendance returns None
            win_dl_exe = fake_home / "Downloads" / "XMUM-Attendance-Windows.exe"
            win_dl_exe.write_bytes(b"MZ" + b"\x00" * 64)
            p_win = detect_install_location_prompt(
                {"mode": "windows_exe", "exe_path": win_dl_exe},
                home_dir=fake_home,
                local_appdata=str(fake_local_app),
            )
            self.assertIsNotNone(p_win)
            self.assertEqual(p_win["kind"], "windows_install_local")

            win_installed = fake_local_app / "XMUM-Attendance" / "XMUM-Attendance-Windows.exe"
            self.assertIsNone(
                detect_install_location_prompt(
                    {"mode": "windows_exe", "exe_path": win_installed},
                    home_dir=fake_home,
                    local_appdata=str(fake_local_app),
                )
            )

            # 3. Windows install_app_to_standard_location copies EXE & invokes shortcut creation + relaunch
            ps_calls = []
            popens = []
            with (
                mock.patch("xmum_attendance.updater.subprocess.run", side_effect=lambda cmd, **kw: ps_calls.append(cmd)),
                mock.patch("xmum_attendance.updater.subprocess.Popen", side_effect=lambda cmd, **kw: popens.append(cmd)),
            ):
                res_win = install_app_to_standard_location(
                    {"mode": "windows_exe", "exe_path": win_dl_exe},
                    home_dir=fake_home,
                    local_appdata=str(fake_local_app),
                )
            self.assertEqual(res_win["status"], "restarting")
            self.assertTrue(win_installed.is_file())
            self.assertTrue(any("CreateShortcut" in " ".join(c) for c in ps_calls))
            self.assertEqual(popens, [[str(win_installed)]])

            # 4. DesktopController exposes installPrompt, handles install_to_apps & dismiss_install_prompt
            args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
            quits = []
            saved_prefs = {}
            ctrl = DesktopController(
                args,
                on_quit=lambda: quits.append(True),
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
                save_prefs_fn=lambda p: saved_prefs.update(p),
                install_prompt_fn=lambda: dict(p_dmg),
                install_move_fn=lambda: {"status": "restarting", "message": "Moved to Applications…"},
                enable_background_threads=False,
            )
            self.assertEqual(ctrl.get_state()["installPrompt"]["kind"], "macos_move_apps")
            self.assertTrue(ctrl.handle_action({"action": "install_to_apps"})["ok"])
            deadline = time.time() + 2.0
            while time.time() < deadline and not quits:
                time.sleep(0.02)
            self.assertEqual(len(quits), 1)
            self.assertEqual(ctrl.get_state()["installPrompt"]["state"], "restarting")

            ctrl2 = DesktopController(
                args,
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
                save_prefs_fn=lambda p: saved_prefs.update(p),
                install_prompt_fn=lambda: dict(p_dmg),
                enable_background_threads=False,
            )
            self.assertTrue(ctrl2.handle_action({"action": "dismiss_install_prompt"})["ok"])
            self.assertIsNone(ctrl2.get_state()["installPrompt"])
            self.assertTrue(saved_prefs.get("dismiss_install_prompt"))

    def test_multi_account_launch_chooser_back_button_delete_and_ios_store(self):
        from xmum_attendance.desktop_bridge import DesktopController

        store = {
            "active": "CST2309001",
            "accounts": {"CST2309001": "pw1", "AIT2309002": "pw2"},
        }
        checkin_users = []

        def fake_load():
            act = store["active"]
            return (act, store["accounts"][act]) if act in store["accounts"] else ("", "")

        def fake_save(u, p):
            store["accounts"][u] = p
            store["active"] = u

        def fake_list():
            act = store["active"]
            rest = [k for k in store["accounts"] if k != act]
            return ([act] + rest) if act in store["accounts"] else rest

        def fake_switch(u):
            if u in store["accounts"]:
                store["active"] = u

        def fake_remove(u):
            store["accounts"].pop(u, None)
            if store["active"] == u:
                store["active"] = next(iter(store["accounts"]), "")

        def fake_runner(u, p, **_kw):
            checkin_users.append(u)
            return (
                {
                    "status": "none_open",
                    "classes": [{"courseCode": "CST101", "courseName": f"Class for {u}", "startClassTime": "10:00", "endClassTime": "12:00"}],
                    "date_iso": "2026-12-16",
                    "semester_id": "2026/09",
                    "session": object(),
                },
                {},
            )

        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=fake_load,
            save_creds_fn=fake_save,
            list_accounts_fn=fake_list,
            switch_account_fn=fake_switch,
            remove_account_fn=fake_remove,
            checkin_runner=fake_runner,
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            load_schedule_cache_fn=lambda _u: None,
            save_schedule_cache_fn=lambda _u, _s: None,
            clear_schedule_cache_fn=lambda _u=None: None,
            install_prompt_fn=lambda: None,
            enable_background_threads=False,
        )

        # 1. Launching with >1 saved accounts opens the Account Chooser instead of silently auto-signing in
        ctrl.start()
        v0 = ctrl.get_state()["view"]
        self.assertEqual(v0["screen"], "login")
        self.assertTrue(v0["chooserMode"])
        self.assertFalse(v0["canGoBack"])
        self.assertEqual(v0["heading"], "Choose account")
        self.assertEqual(v0["savedAccounts"], ["CST2309001", "AIT2309002"])
        self.assertEqual(checkin_users, [])

        # 2. Selecting an account runs check-in for that account
        self.assertTrue(ctrl.handle_action({"action": "use_saved_account", "username": "AIT2309002"})["ok"])
        deadline = time.time() + 3.0
        while time.time() < deadline and ctrl.get_state()["view"].get("screen") != "today":
            time.sleep(0.02)
        self.assertEqual(checkin_users, ["AIT2309002"])
        self.assertEqual(ctrl.get_state()["view"]["screen"], "today")
        self.assertEqual(ctrl.get_state()["activeUser"], "AIT2309002")

        # 3. Clicking Account opens Accounts screen with canGoBack=True without wiping cached Today state
        self.assertTrue(ctrl.handle_action({"action": "switch_account_open"})["ok"])
        v_acct = ctrl.get_state()["view"]
        self.assertEqual(v_acct["screen"], "login")
        self.assertTrue(v_acct["canGoBack"])
        self.assertTrue(v_acct["chooserMode"])
        self.assertEqual(v_acct["activeAccount"], "AIT2309002")

        # 4. Deleting a non-active account preserves canGoBack=True
        self.assertTrue(ctrl.handle_action({"action": "forget_account", "username": "CST2309001"})["ok"])
        v_after_del_other = ctrl.get_state()["view"]
        self.assertEqual(v_after_del_other["savedAccounts"], ["AIT2309002"])
        self.assertTrue(v_after_del_other["canGoBack"])

        # 5. Clicking Back restores Today immediately without triggering a fresh check-in
        self.assertTrue(ctrl.handle_action({"action": "cancel_account_switch"})["ok"])
        v_back = ctrl.get_state()["view"]
        self.assertEqual(v_back["screen"], "today")
        self.assertEqual(checkin_users, ["AIT2309002"])

        # 6. Deleting the active account clears canGoBack and shows fresh Sign in when none remain
        self.assertTrue(ctrl.handle_action({"action": "switch_account_open"})["ok"])
        self.assertTrue(ctrl.handle_action({"action": "forget_account", "username": "AIT2309002"})["ok"])
        v_empty = ctrl.get_state()["view"]
        self.assertEqual(v_empty["screen"], "login")
        self.assertFalse(v_empty["canGoBack"])
        self.assertFalse(v_empty["chooserMode"])
        self.assertEqual(v_empty["savedAccounts"], [])

        # 7. Verify iOS multi-account Keychain store via Node (legacy migration + switch + delete)
        if shutil.which("node"):
            ios_script = Path(__file__).resolve().parents[1] / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_code = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
const kv = new Map([["xmum_att_user", "CST2309001"], ["xmum_att_pass", "pw1"]]);
const fakeKc = {{
  contains: (k) => kv.has(k),
  get: (k) => kv.get(k),
  set: (k, v) => kv.set(k, v),
  remove: (k) => kv.delete(k),
}};
const s = mod.createKeychainAccountStore(fakeKc);
assert.deepStrictEqual(s.listAccounts(), ["CST2309001"]);
assert.deepStrictEqual(s.loadActive(), {{ username: "CST2309001", password: "pw1" }});
s.saveAccount("ait2309002", "pw2");
assert.deepStrictEqual(s.listAccounts(), ["AIT2309002", "CST2309001"]);
assert.strictEqual(s.activeUser(), "AIT2309002");
assert.deepStrictEqual(s.switchAccount("CST2309001"), {{ username: "CST2309001", password: "pw1" }});
assert.deepStrictEqual(s.listAccounts(), ["CST2309001", "AIT2309002"]);
s.removeAccount("CST2309001");
assert.deepStrictEqual(s.listAccounts(), ["AIT2309002"]);
assert.deepStrictEqual(s.loadActive(), {{ username: "AIT2309002", password: "pw2" }});
s.removeAccount("AIT2309002");
assert.deepStrictEqual(s.listAccounts(), []);
assert.strictEqual(s.loadActive(), null);
"""
            res = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"iOS store test failed:\n{res.stderr}\n{res.stdout}")

    def test_regression_audit_fixes_ci_desktop_updater_autorunner_server_and_ios(self):
        from xmum_attendance.autorunner import AutoCheckinRunner
        from xmum_attendance.background import build_macos_plist
        from xmum_attendance.credentials import load_credentials, save_credentials
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.room_ap import parse_windows_wifi_interface
        from xmum_attendance.updater import commit_staged_update
        from server.ap_registry_server import RoomAPRequestHandler, _RegistryServer, _SlidingWindowLimiter

        repo_root = Path(__file__).resolve().parents[1]

        # 1. GitHub Actions workflow never uses secrets.* inside step/job if: expressions
        wf_text = (repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        for idx, line in enumerate(wf_text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("if:"):
                self.assertNotIn("secrets.", stripped, f"release.yml:{idx} must not reference secrets.* in if:")

        # 2. DesktopController: time imported (_wait_until_checkin_settles), PIN stops watcher & suppresses alert,
        #    force_refresh updates Today classes, and empty calendar doesn't poison cache
        watcher_instances = []

        class _FakeWatcher:
            def __init__(self, u, p, on_open_classes=None, notify_fn=None):
                self.notified_keys = set()
                self.started = False
                self.stopped = False
                watcher_instances.append(self)

            def start(self):
                self.started = True

            def stop(self):
                self.stopped = True

        fetch_count = [0]

        def fake_fetch_date(u, p, date_iso=None, **_kw):
            fetch_count[0] += 1
            return {
                "status": "status_only",
                "classes": [
                    {
                        "courseCode": "CST401",
                        "courseName": f"Refreshed #{fetch_count[0]}",
                        "startClassTime": "10:00",
                        "endClassTime": "12:00",
                        "settingId": f"s{fetch_count[0]}",
                    }
                ],
                "date_iso": date_iso,
                "semester_id": "2026/09",
                "session": object(),
            }

        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw1"),
            list_accounts_fn=lambda: ["CST2309001"],
            fetch_date_fn=fake_fetch_date,
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            load_schedule_cache_fn=lambda _u: None,
            save_schedule_cache_fn=lambda _u, _s: None,
            clear_schedule_cache_fn=lambda _u=None: None,
            install_prompt_fn=lambda: None,
            watcher_cls=_FakeWatcher,
            enable_background_threads=False,
        )
        # _wait_until_checkin_settles must not raise NameError for missing time import
        ctrl._wait_until_checkin_settles(max_wait=0.01)

        # PIN error suppresses watcher open alerts
        ctrl._show_error("PIN required", "Enter lecturer PIN", ask_pin=True)
        self.assertEqual(
            ctrl._handle_watcher_open(
                [{"courseCode": "CST101", "roomName": "A1#201", "settingId": "s1"}],
                [{"courseCode": "CST101", "roomName": "A1#201", "settingId": "s1"}],
            ),
            "noop",
        )

        # Force-refreshing Today updates classes even when _last_today already exists
        ctrl._last_today = {
            "raw_classes": [],
            "classes": [],
            "view": {"screen": "today", "dateIso": "2026-12-17", "classes": []},
        }
        ctrl.load_schedule_day("today", force_refresh=True)
        deadline = time.time() + 2.0
        while time.time() < deadline and not ctrl.get_state()["view"].get("classes"):
            time.sleep(0.02)
        self.assertEqual(ctrl.get_state()["view"]["screen"], "today")
        self.assertIn("Refreshed #1", ctrl.get_state()["view"]["classes"][0]["title"])

        # 3. Windows updater .bat uses chcp 65001, delayed expansion, and ping (never timeout)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            exe_p = td_path / "XMUM-Attendance-Windows.exe"
            staged_p = td_path / "staged.exe"
            exe_p.write_bytes(b"MZ" + b"\x00" * 64)
            staged_p.write_bytes(b"MZ" + b"\x00" * 64)
            with mock.patch("xmum_attendance.updater.subprocess.Popen"):
                commit_staged_update(
                    {"status": "staged", "mode": "windows_exe", "exe_path": str(exe_p), "staged_exe": str(staged_p)},
                    relaunch=True,
                )
            bat_text = (td_path / "_xmum_update.bat").read_text(encoding="utf-8")
            self.assertIn("chcp 65001", bat_text)
            self.assertIn("setlocal enabledelayedexpansion", bat_text)
            self.assertIn("ping -n 2 127.0.0.1", bat_text)
            self.assertIn("!RETRIES!", bat_text)
            self.assertNotIn("timeout /t", bat_text)

        # 4. AutoCheckinRunner does not mark unopened back-to-back class as done
        cls1 = {"courseCode": "CST101", "courseName": "First", "startClassTime": "09:00", "endClassTime": "11:00", "settingId": "s1", "studentCourseSign": "1", "attendanceStatus": "0"}
        cls2 = {"courseCode": "CST102", "courseName": "Second", "startClassTime": "11:00", "endClassTime": "13:00", "settingId": "", "studentCourseSign": "0", "attendanceStatus": "0"}
        runner = AutoCheckinRunner(
            "CST2309001",
            "pw",
            now_fn=lambda: ("2026-12-17", "10:55", 10 * 60 + 55, 0),
            fetch_fn=lambda *a, **kw: {"classes": [cls1, cls2], "session": object(), "semester_id": "2026/09"},
            checkin_fn=lambda *a, **kw: ({"status": "signed_in", "results": [cls1]}, {}),
            notify_fn=lambda *a: None,
            lead_minutes=10,
        )
        state, _ = runner.step()
        self.assertEqual(state, "active")
        self.assertIn(runner._key("2026-12-17", cls1), runner._done_keys)
        self.assertNotIn(runner._key("2026-12-17", cls2), runner._done_keys)

        # 5. macOS LaunchAgent plist supports run_at_load=False
        plist_no_run = build_macos_plist(["/usr/bin/true"], Path("/tmp/watch.log"), run_at_load=False)
        self.assertIn("<key>RunAtLoad</key>\n    <false/>", plist_no_run)

        # 6. Non-English Windows netsh output parses signal % and band
        zh_netsh = "    SSID                   : Student-5G\n    AP BSSID               : bc:62:0e:09:fe:55\n    无线电类型             : 802.11ax\n    波段                   : 5 GHz\n    信号                   : 84%\n"
        parsed_zh = parse_windows_wifi_interface(zh_netsh)
        self.assertEqual(parsed_zh["signal_pct"], 84)
        self.assertEqual(parsed_zh["band"], "802.11ax")

        # 7. POSIX credential loader preserves leading/trailing password spaces
        with tempfile.TemporaryDirectory() as td:
            env_f = Path(td) / "creds.env"
            save_credentials("CST2309001", " p@ss word ", platform="linux", posix_path=env_f)
            u_loaded, p_loaded = load_credentials(env={}, platform="linux", posix_path=env_f)
            self.assertEqual((u_loaded, p_loaded), ("CST2309001", " p@ss word "))

        # 8. AP Registry server daemon_threads, timeout, and limiter GC
        self.assertTrue(_RegistryServer.daemon_threads)
        self.assertIsNotNone(RoomAPRequestHandler.timeout)
        lim = _SlidingWindowLimiter()
        self.assertTrue(lim.allow("1.2.3.4", "GET", 5))

        # 9. iOS executeAttendanceFlow rejects meta.success=true + data=false when unverified
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_code = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
(async () => {{
  const cls = {{ courseCode: "CST101", courseName: "Test", roomName: "A1#201", startClassTime: "00:01", endClassTime: "23:59", settingId: "s1", studentCourseSign: "1", attendanceStatus: "0" }};
  const res = await mod.executeAttendanceFlow({{ mode: "direct", attempt: 3, maxAttempts: 3, syncAp: false }}, {{
    creds: {{ username: "CST2309001", password: "pw" }},
    interactive: false,
    loginCas: async () => ({{ token: "t" }}),
    fetchSemester: async () => "2026/09",
    fetchClasses: async () => [cls],
    submitAttendance: async () => ({{ meta: {{ success: true, message: "Wrong AP" }}, data: false }}),
    notify: async () => {{}},
    loadCache: () => ({{}}),
    saveCache: () => {{}},
    fetchRoomAps: async () => null,
    postRoomAp: async () => false,
  }});
  assert.strictEqual(res.outcome, "failed");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            proc = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"iOS false-positive test failed:\n{proc.stderr}\n{proc.stdout}")

    def test_wave2_bug_hunt_regressions(self):
        import argparse
        import hashlib
        import http.client
        import importlib.util
        import socket
        from server.ap_registry_server import _SlidingWindowLimiter
        from xmum_attendance.cas_rsa import encrypt_cas_password as py_rsa
        from xmum_attendance.client import HttpTransport, is_submit_success
        from xmum_attendance.credentials import (
            list_saved_accounts,
            load_credentials,
            save_credentials,
            switch_saved_account,
        )
        from xmum_attendance.desktop_bridge import DesktopBridgeServer, DesktopController
        from xmum_attendance.notifier import _escape_ps_single, send_notification
        from xmum_attendance.srun import ensure_srun_portal_login, srun_login
        from xmum_attendance.updater import check_for_update, commit_staged_update
        from xmum_attendance.wifi import ensure_campus_wifi

        repo_root = Path(__file__).resolve().parent.parent

        # 1. Non-ASCII CAS RSA password no longer raises ValueError & matches Android Termux script
        enc_non_ascii = py_rsa("密码test123")
        self.assertTrue(len(enc_non_ascii) >= 256)
        self.assertEqual(py_rsa("   "), "")

        android_path = repo_root / "mobile" / "android" / "android_checkin.py"
        aspec = importlib.util.spec_from_file_location("xmum_android_w2", android_path)
        amod = importlib.util.module_from_spec(aspec)
        aspec.loader.exec_module(amod)
        self.assertEqual(amod.encrypt_cas_password("密码test123"), enc_non_ascii)
        self.assertEqual(amod.encrypt_cas_password("   "), "")

        # 2. Windows notifier neutralizes Unicode curly quotes via Base64 UTF-8 (no command injection)
        self.assertNotIn("\u2019", _escape_ps_single("Women\u2019s; calc.exe"))
        win_cmds = []
        self.assertTrue(
            send_notification(
                "XMUM",
                "Women\u2019s Studies; Start-Process calc #",
                platform="win32",
                run_fn=lambda c: (win_cmds.append(c) or 0),
            )
        )
        ps_body = win_cmds[0][-1]
        self.assertIn("FromBase64String", ps_body)
        self.assertNotIn("Start-Process calc", ps_body)

        # 3. HttpTransport retries on a fresh socket even when 2 stale sockets sit in the pool
        transport = HttpTransport(timeout=2.0)

        class _DeadConn:
            def __init__(self):
                self.closed = False

            def request(self, *a, **kw):
                raise http.client.RemoteDisconnected("stale")

            def close(self):
                self.closed = True

        class _FreshResp:
            status = 200
            will_close = False
            msg = http.client.HTTPMessage()

            def read(self):
                return b'{"ok":true}'

            def getheaders(self):
                return [("Content-Type", "application/json")]

        class _FreshConn:
            def __init__(self, *a, **kw):
                self.used = False

            def request(self, *a, **kw):
                self.used = True

            def getresponse(self):
                return _FreshResp()

            def close(self):
                pass

        d1, d2 = _DeadConn(), _DeadConn()
        transport._pool[("https", "acad.xmu.edu.my", 443)] = [d1, d2]
        with mock.patch("xmum_attendance.client.http.client.HTTPSConnection", _FreshConn):
            st, _, raw = transport.request("https://acad.xmu.edu.my/ping")
        self.assertEqual(st, 200)
        self.assertEqual(raw, b'{"ok":true}')
        self.assertTrue(d1.closed and d2.closed)

        # 4. is_submit_success handles non-numeric statusCode without ValueError
        self.assertFalse(is_submit_success({"meta": {"statusCode": "FAIL"}, "data": None}))
        self.assertTrue(is_submit_success({"meta": {"statusCode": "200"}}))

        # 5. srun_login detects ip_already_online_error even when error=='ok', and ensure_srun_portal_login recovers
        calls_srun = []

        def fake_srun_get(url, _timeout):
            calls_srun.append(url)
            if "rad_user_info" in url:
                return 'cb({"error":"not_online_error","online_ip":"10.72.1.5"})'
            if "get_challenge" in url:
                return 'cb({"challenge":"tok123","client_ip":"10.72.1.5"})'
            if "action=logout" in url:
                return 'cb({"error":"ok","res":"ok"})'
            if "action=login" in url:
                login_n = sum(1 for u in calls_srun if "action=login" in u)
                if login_n == 1:
                    return 'cb({"error":"ok","res":"ok","suc_msg":"ip_already_online_error","ecode":0})'
                return 'cb({"error":"ok","res":"ok","suc_msg":"login_ok","client_ip":"10.72.1.5"})'
            return 'cb({})'

        bad_direct = srun_login(
            "CST2309001",
            "pw",
            ip="10.72.1.5",
            get_fn=lambda u, t: 'cb({"challenge":"c","client_ip":"10.72.1.5"})'
            if "get_challenge" in u
            else 'cb({"error":"ok","res":"ok","suc_msg":"ip_already_online_error"})',
        )
        self.assertFalse(bad_direct["ok"])
        self.assertTrue(bad_direct["already_online_conflict"])

        srun_rec = ensure_srun_portal_login(
            "CST2309001",
            "pw",
            ip="10.72.1.5",
            get_fn=fake_srun_get,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(srun_rec["ok"])
        self.assertTrue(srun_rec["reauthenticated"])

        # 6. macOS Keychain fallback split-brain: saving CST2 when Keychain fails updates active account
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            env_f = td_p / "creds.env"
            idx_f = td_p / "accounts.json"
            kc_store = {}
            kc_fail_writes = [False]

            def fake_sec(cmd, **_kw):
                if "add-generic-password" in cmd:
                    if kc_fail_writes[0]:
                        return 1, "", "locked"
                    acct = cmd[cmd.index("-a") + 1]
                    pw = cmd[cmd.index("-w") + 1]
                    kc_store[acct] = pw
                    return 0, "", ""
                if "find-generic-password" in cmd:
                    if "-a" in cmd:
                        acct = cmd[cmd.index("-a") + 1]
                        if acct in kc_store:
                            return 0, kc_store[acct], ""
                        return 44, "", "not found"
                    return 44, "", "not found"
                return 0, "", ""

            save_credentials("CST1", "pw1", platform="darwin", posix_path=env_f, accounts_path=idx_f, use_keychain=True, security_run_fn=fake_sec)
            kc_fail_writes[0] = True
            save_credentials("CST2", "pw2", platform="darwin", posix_path=env_f, accounts_path=idx_f, use_keychain=True, security_run_fn=fake_sec)
            self.assertEqual(
                load_credentials(env={}, platform="darwin", posix_path=env_f, accounts_path=idx_f, use_keychain=True, security_run_fn=fake_sec),
                ("CST2", "pw2"),
            )
            self.assertEqual(
                list_saved_accounts(platform="darwin", posix_path=env_f, accounts_path=idx_f, use_keychain=True, security_run_fn=fake_sec),
                ["CST2", "CST1"],
            )
            self.assertEqual(
                switch_saved_account("CST1", platform="darwin", posix_path=env_f, accounts_path=idx_f, use_keychain=True, security_run_fn=fake_sec),
                ("CST1", "pw1"),
            )
            self.assertEqual(
                load_credentials(env={}, platform="darwin", posix_path=env_f, accounts_path=idx_f, use_keychain=True, security_run_fn=fake_sec),
                ("CST1", "pw1"),
            )
            if os.name == "posix":
                self.assertEqual(os.stat(env_f).st_mode & 0o777, 0o600)

        # 7. check_for_update(raise_on_error=True) propagates errors so startup 30s retry actually runs
        with self.assertRaises(RuntimeError):
            check_for_update("1.9.14", fetch_fn=lambda *a: (503, b"unavailable"), raise_on_error=True)

        # 8. DesktopController: _checkin_in_flight clears on day nav, offline Today stays sanitized,
        #    cancel_account_switch respects isAuthError, install_to_apps clears staged update, SSE closes cleanly
        watcher_starts = []

        class _TrackWatcher:
            def __init__(self, *a, **kw):
                self.notified_keys = set()

            def start(self):
                watcher_starts.append(len(self.notified_keys))

            def stop(self):
                pass

        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw1"),
            list_accounts_fn=lambda: ["CST2309001"],
            fetch_date_fn=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("offline")),
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            load_schedule_cache_fn=lambda _u: None,
            save_schedule_cache_fn=lambda _u, _s: None,
            clear_schedule_cache_fn=lambda _u=None: None,
            install_prompt_fn=lambda: {"kind": "macos_move_apps", "state": "ready"},
            install_move_fn=lambda: {"status": "restarting", "message": "Moved"},
            watcher_cls=_TrackWatcher,
            enable_background_threads=False,
        )
        # Check-in interrupted by uncached schedule load must clear _checkin_in_flight
        ctrl._checkin_in_flight = True
        ctrl.load_schedule_day("tomorrow", force_refresh=True)
        self.assertFalse(ctrl._checkin_in_flight)

        # Offline fallback on Today refresh renders screen='today' with canCheckin=False
        today_iso = __import__("xmum_attendance.client", fromlist=["get_kl_now"]).get_kl_now()[0]
        ctrl._schedule_cache[today_iso] = {
            "date_iso": today_iso,
            "classes": [{"courseCode": "CST101", "courseName": "Alg", "startClassTime": "00:01", "endClassTime": "23:59", "settingId": "s1", "attendanceStatus": "0"}],
        }
        ctrl.load_schedule_day("today", force_refresh=True)
        deadline = time.time() + 2.0
        while time.time() < deadline and ctrl.get_state()["view"].get("kind") != "offline_cached":
            time.sleep(0.02)
        v_off = ctrl.get_state()["view"]
        self.assertEqual(v_off["screen"], "today")
        self.assertEqual(v_off["kind"], "offline_cached")
        self.assertFalse(v_off["classes"][0]["canCheckin"])
        self.assertEqual(v_off["classes"][0]["badge"], "Offline")

        # cancel_account_switch from isAuthError does NOT start watcher
        ctrl._show_error("Password rejected", "Wrong pw", is_auth_error=True, auth_user="CST2309001")
        watcher_starts.clear()
        ctrl.handle_action({"action": "switch_account_open", "prefillUser": "CST2309001", "focusPassword": True})
        ctrl.handle_action({"action": "cancel_account_switch"})
        self.assertEqual(watcher_starts, [])

        # install_to_apps clears _staged_update so shutdown() does not double-commit
        ctrl._staged_update = {"status": "staged", "mode": "macos_app", "tmp_dir": "/nonexistent-w2-test"}
        ctrl._staged_committed = False
        ctrl.handle_action({"action": "install_to_apps"})
        deadline = time.time() + 2.0
        while time.time() < deadline and ctrl._staged_update is not None:
            time.sleep(0.02)
        self.assertIsNone(ctrl._staged_update)
        self.assertTrue(ctrl._staged_committed)

        # SSE /api/events sends Connection: close and cleanly reaches EOF on stop()
        srv = DesktopBridgeServer(ctrl)
        srv.start()
        try:
            sock = socket.create_connection(("127.0.0.1", srv.port), timeout=3.0)
            try:
                req_raw = (
                    f"GET /api/events?token={srv.token} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{srv.port}\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req_raw)
                chunk1 = sock.recv(4096)
                self.assertIn(b"text/event-stream", chunk1)
                self.assertIn(b"Connection: close", chunk1)
                ctrl.shutdown()
                # Must receive EOF promptly instead of hanging forever
                eof_seen = False
                end_t = time.time() + 2.5
                while time.time() < end_t:
                    data = sock.recv(4096)
                    if not data:
                        eof_seen = True
                        break
                self.assertTrue(eof_seen, "SSE socket did not close after shutdown()")
            finally:
                sock.close()
        finally:
            srv.stop()

        # 9. Windows updater .bat preserves '!' and '%' characters in paths safely
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            weird_dir = td_p / "Bob!100%"
            weird_dir.mkdir()
            exe_p = weird_dir / "XMUM-Attendance-Windows.exe"
            staged_p = weird_dir / "XMUM-Attendance-Windows.exe.new"
            exe_p.write_bytes(b"MZ" + b"\x00" * 64)
            staged_p.write_bytes(b"MZ" + b"\x00" * 64)
            with mock.patch("xmum_attendance.updater.subprocess.Popen"):
                commit_staged_update(
                    {"status": "staged", "mode": "windows_exe", "exe_path": str(exe_p), "staged_exe": str(staged_p)},
                    relaunch=True,
                )
            bat = (weird_dir / "_xmum_update.bat").read_text(encoding="utf-8")
            self.assertIn("setlocal disabledelayedexpansion", bat)
            self.assertIn("Bob!100%%", bat)
            self.assertIn('move /Y "!SRC!" "!DST!"', bat)
            self.assertIn('start "" "!DST!"', bat)

        # 10. wifi.py propagates auth_failed from targeted connect without falling through to power-cycle
        mac_cmds_auth = []

        def fake_mac_run_auth(cmd):
            mac_cmds_auth.append(cmd)
            if cmd == ["networksetup", "-listallhardwareports"]:
                return 0, "Hardware Port: Wi-Fi\nDevice: en0\n", ""
            if cmd == ["networksetup", "-listpreferredwirelessnetworks", "en0"]:
                return 0, "Preferred networks on en0:\n\tStudent\n", ""
            return 0, "", ""

        res_auth = ensure_campus_wifi(
            lookup_fn=lambda _: "10.68.102.2",
            run_fn=fake_mac_run_auth,
            sleep_fn=lambda _: None,
            platform="darwin",
            force_refresh=True,
            target_bssids=["aa:bb:cc:dd:ee:11"],
            wifi_username="CST2309001",
            wifi_password="wrong",
            targeted_connect_fn=lambda **kw: {"on_campus": False, "auth_failed": True, "reason": "srun_auth_failed", "error": "Wrong password"},
        )
        self.assertTrue(res_auth.get("auth_failed"))
        self.assertNotIn(["networksetup", "-setairportpower", "en0", "off"], mac_cmds_auth)

        # 11. _SlidingWindowLimiter caps memory strictly at MAX_KEYS under active IP burst
        lim = _SlidingWindowLimiter()
        for i in range(4300):
            self.assertTrue(lim.allow(f"10.0.{i // 256}.{i % 256}", "GET", 10))
        self.assertLessEqual(len(lim._hits), lim.MAX_KEYS)

        # 12. android_checkin.py rejects truncated scripts, checks SHA-256 digest, and doesn't throttle on network error
        trunc_src = android_path.read_text(encoding="utf-8")[:24000]
        self.assertFalse(amod.is_valid_android_script_payload(trunc_src))
        self.assertTrue(amod.is_valid_android_script_payload(android_path.read_text(encoding="utf-8")))
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            scr = Path(td) / "android_checkin.py"
            scr.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            # Network error must NOT persist lastUpdateCheckAt
            err_res = amod.check_and_apply_self_update(
                current_version="1.0.0",
                force=False,
                state_path=sp,
                script_path=scr,
                fetch_release_fn=lambda _u, _t: (503, b"err"),
                now_fn=lambda: 5000.0,
            )
            self.assertEqual(err_res["reason"], "http_503")
            # Next call immediately afterwards must NOT be throttled
            good_src = android_path.read_text(encoding="utf-8")
            bad_sha = amod.check_and_apply_self_update(
                current_version="1.0.0",
                force=False,
                state_path=sp,
                script_path=scr,
                fetch_release_fn=lambda _u, _t: (
                    200,
                    json.dumps(
                        {
                            "tag_name": "v9.9.9",
                            "assets": [
                                {
                                    "name": "android_checkin.py",
                                    "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v9.9.9/android_checkin.py",
                                    "digest": "sha256:" + ("0" * 64),
                                }
                            ],
                        }
                    ).encode(),
                ),
                download_fn=lambda _u, _t: good_src,
                now_fn=lambda: 5010.0,
            )
            self.assertEqual(bad_sha["reason"], "checksum_mismatch")
            good_sha = hashlib.sha256(good_src.encode("utf-8")).hexdigest()
            ok_sha = amod.check_and_apply_self_update(
                current_version="1.0.0",
                force=True,
                state_path=sp,
                script_path=scr,
                fetch_release_fn=lambda _u, _t: (
                    200,
                    json.dumps(
                        {
                            "tag_name": "v9.9.9",
                            "assets": [
                                {
                                    "name": "android_checkin.py",
                                    "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v9.9.9/android_checkin.py",
                                    "digest": f"sha256:{good_sha}",
                                }
                            ],
                        }
                    ).encode(),
                ),
                download_fn=lambda _u, _t: good_src,
                now_fn=lambda: 5020.0,
            )
            self.assertTrue(ok_sha["updated"])

        # 13. build_shortcut.py safely URL-encodes & JSON-escapes custom script names
        bspec = importlib.util.spec_from_file_location("xmum_build_shortcut_w2", repo_root / "mobile" / "ios" / "build_shortcut.py")
        bmod = importlib.util.module_from_spec(bspec)
        bspec.loader.exec_module(bmod)
        wf_special = bmod.build_shortcut_dict(script_name='XMUM & "Test"#1')
        url_action = next(
            a["WFWorkflowActionParameters"]["WFURLActionURL"]
            for a in wf_special["WFWorkflowActions"]
            if a["WFWorkflowActionIdentifier"] == "is.workflow.actions.url"
        )
        setup_special = bmod.build_setup_shortcut_dict(script_name='XMUM & "Test"#1')
        setup_script = setup_special["WFWorkflowActions"][0]["WFWorkflowActionParameters"]["script"]
        self.assertIn("XMUM%20%26%20%22Test%22%231", url_action)
        self.assertIn(r'\"Test\"', setup_script)

        # 14. iOS Scriptable Wave 2 fixes (folded Set-Cookie, non-interactive reset, null release, bestFinal parity)
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_w2 = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
(async () => {{
  // Folded Set-Cookie with ', ' must preserve Authorization and ignore Expires comma
  const cmap = new Map();
  mod.absorbResponseCookies(cmap, {{
    response: {{
      headers: {{
        "Set-Cookie": "customsid=abc123; Expires=Thu, 01 Jan 2026 00:00:00 GMT; Path=/; HttpOnly, Authorization=jwt456; Path=/"
      }}
    }}
  }});
  assert.strictEqual(cmap.get("customsid"), "abc123");
  assert.strictEqual(cmap.get("Authorization"), "jwt456");

  // Non-interactive forceReset returns null without calling Alert
  const fakeStore = {{ listAccounts: () => ["CST1"], activeUser: () => "CST1", loadActive: () => ({{ username: "CST1", password: "pw" }}) }};
  const credsRes = await mod.ensureCredentials(true, {{ interactive: false, store: fakeStore }});
  assert.strictEqual(credsRes, null);

  // null release (HTTP 403/500) returns network_error, NOT up_to_date
  const updNull = await mod.checkAndApplySelfUpdate({{
    currentVersion: "1.9.15",
    force: true,
    loadMeta: () => ({{}}),
    saveMeta: () => {{}},
    fetchRelease: async () => null,
  }});
  assert.strictEqual(updNull.reason, "network_error");

  // bestFinal rounding parity with Python (projTotalH=30, absentH=6.01 -> 79.9667 -> 80.0 -> '0 skips left')
  const sum = mod.computeAttendanceSummary(
    [{{ courseId: "c1", courseCode: "AIT103", courseName: "AI", attendedCount: 10, absentCount: 3, attendedLearningTime: 21.99, absenceHours: 6.01, actualLearningTime: 28.0 }}],
    [{{ courseId: "c1", courseCode: "AIT103", courseName: "AI", arrangeDate: "2026-12-20", startClassTime: "10:00", endClassTime: "12:00", attendanceStatus: "" }}],
    {{ semesterId: "2026/09", nowDateISO: "2026-12-17", nowHHmm: "09:00" }}
  );
  assert.strictEqual(sum.courses[0].skipLabel, "0 skips left");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            proc2 = subprocess.run(["node", "-e", node_w2], capture_output=True, text=True, check=False)
            self.assertEqual(proc2.returncode, 0, f"iOS Wave 2 node tests failed:\n{proc2.stderr}\n{proc2.stdout}")

    def test_wave3_bug_hunt_and_apple_craft_regressions(self):
        import argparse
        import datetime as _dt
        import shutil
        import subprocess
        from xmum_attendance import autorunner as ar_mod
        from xmum_attendance import background as bg_mod
        from xmum_attendance import room_ap as rap_mod
        from xmum_attendance.client import get_kl_now
        from xmum_attendance.desktop_bridge import DesktopController

        repo_root = Path(__file__).resolve().parent.parent

        # 1. report_verified_room_ap rejects non-campus personal SSIDs (no local cache leak, no remote POST)
        with tempfile.TemporaryDirectory() as td:
            ap_cache = Path(td) / "room_aps.json"
            posts = []
            res_home = rap_mod.report_verified_room_ap(
                "A1#201",
                {"ssid": "HomeWiFi-5G", "bssid": "aa:bb:cc:dd:ee:01", "signal_pct": 95},
                sync_enabled=True,
                cache_path=ap_cache,
                post_fn=lambda u, p, t: (posts.append((u, p)), (200, b"{}"))[1],
            )
            self.assertFalse(res_home["recorded_local"])
            self.assertFalse(res_home["synced"])
            self.assertEqual(res_home["reason"], "off_campus_ssid")
            self.assertEqual(posts, [])
            self.assertFalse(ap_cache.exists())

        # 2. Windows 11 netsh NIC Description with '802.11ac' must NOT corrupt Band : 5 GHz
        win_netsh = (
            "    Name                   : Wi-Fi\n"
            "    Description            : Realtek 8822CE Wireless LAN 802.11ac PCI-E NIC\n"
            "    SSID                   : Student-5G\n"
            "    AP BSSID               : bc:62:0e:09:fe:55\n"
            "    Radio type             : 802.11ax\n"
            "    Band                   : 5 GHz\n"
            "    Signal                 : 92%\n"
        )
        parsed_win = rap_mod.parse_windows_wifi_interface(win_netsh)
        self.assertEqual(parsed_win["ssid"], "Student-5G")
        self.assertEqual(parsed_win["band"], "5 GHz")
        self.assertEqual(parsed_win["signal_pct"], 92)

        # 3. _remote_room_for_bssid does not poison cache on transient HTTP/network failures
        rap_mod._REMOTE_ROOM_CACHE.pop("aa:bb:cc:dd:ee:99", None)
        attempts = [0]

        def flaky_lookup(_url, _timeout):
            attempts[0] += 1
            if attempts[0] == 1:
                raise OSError("temporary network outage")
            return (200, json.dumps({"matches": [{"roomName": "A2#G11"}]}).encode())

        self.assertEqual(rap_mod._remote_room_for_bssid("aa:bb:cc:dd:ee:99", fetch_fn=flaky_lookup), "")
        self.assertEqual(rap_mod._remote_room_for_bssid("aa:bb:cc:dd:ee:99", fetch_fn=flaky_lookup), "A2#G11")
        self.assertEqual(attempts[0], 2)
        rap_mod._REMOTE_ROOM_CACHE.pop("aa:bb:cc:dd:ee:99", None)

        # 4. get_known_room_bssids re-reads disk cache under lock so concurrent writes are preserved
        with tempfile.TemporaryDirectory() as td:
            ap_cache = Path(td) / "room_aps.json"

            def concurrent_fetch(_url, _timeout):
                rap_mod.record_local_room_ap("B1#101", "11:22:33:44:55:66", ssid="Student-5G", cache_path=ap_cache)
                return (200, json.dumps({"aps": [{"bssid": "aa:bb:cc:dd:ee:11", "ssid": "Student-5G", "seenCount": 3}]}).encode())

            bssids = rap_mod.get_known_room_bssids("A1#201", sync_enabled=True, cache_path=ap_cache, fetch_fn=concurrent_fetch)
            self.assertIn("aa:bb:cc:dd:ee:11", bssids)
            disk = rap_mod.load_local_ap_cache(cache_path=ap_cache)
            self.assertIn("B1#101", disk)
            self.assertIn("A1#201", disk)

        # 5. DesktopController: failed account switch re-prompts password instead of checking in as previous account;
        #    cache-hit tab clicks bump _active_req_id and clear _checkin_in_flight; offline cached rows sanitize Open -> Offline
        args = argparse.Namespace(code="", status=False, no_wifi_switch=True, no_wifi_refresh=True, no_ap_sync=True, ap_hud=False)
        checkin_calls = []
        ctrl = DesktopController(
            args,
            enable_background_threads=False,
            load_creds_fn=lambda: ("CST1", "pw1"),
            list_accounts_fn=lambda: ["CST1", "AIT2"],
            switch_account_fn=lambda _u: ("", ""),
            checkin_runner=lambda *a, **kw: (checkin_calls.append(a), ({"status": "none_open", "date_iso": "2026-12-17", "classes": []}, {}))[1],
            load_prefs_fn=lambda: {"refresh_wifi": False},
            save_prefs_fn=lambda _p: None,
            load_schedule_cache_fn=lambda _u: {},
            save_schedule_cache_fn=lambda _u, _d: None,
        )
        sw_res = ctrl.handle_action({"action": "use_saved_account", "username": "AIT2"})
        self.assertFalse(sw_res["ok"])
        self.assertEqual(checkin_calls, [])
        snap_sw = ctrl.get_state()
        self.assertEqual(snap_sw["view"]["screen"], "login")
        self.assertEqual(snap_sw["view"]["prefillUser"], "AIT2")
        self.assertIn("re-enter password", snap_sw["view"]["error"].lower())

        today_iso = get_kl_now()[0]
        ctrl._checkin_in_flight = True
        ctrl._active_req_id = 7
        ctrl._schedule_cache[today_iso] = {
            "offline": True,
            "classes": [{"courseCode": "CST401", "courseName": "SE", "roomName": "A1#213", "startClassTime": "00:00", "endClassTime": "23:59", "settingId": "s1", "attendanceStatus": ""}],
        }
        ctrl.load_schedule_day("today", force_refresh=False)
        self.assertGreater(ctrl._active_req_id, 7)
        self.assertFalse(ctrl._checkin_in_flight)
        t_view = ctrl.get_state()["view"]
        self.assertTrue(t_view["offline"])
        self.assertFalse(t_view["classes"][0]["canCheckin"])
        self.assertEqual(t_view["classes"][0]["badge"], "Offline")

        ctrl._checkin_in_flight = True
        prev_req = ctrl._active_req_id
        ctrl._stats_cache = {"semesterId": "2026/09", "thresholdPercent": 80, "overallRatePercent": 92, "atRiskCount": 0, "courses": []}
        ctrl.load_attendance_stats(force_refresh=False)
        self.assertGreater(ctrl._active_req_id, prev_req)
        self.assertFalse(ctrl._checkin_in_flight)

        # 6. macOS _run_mac_enterprise auth_failed=True propagates immediately on fallback call sites
        def fake_mac_run(cmd):
            if cmd[:2] == ["networksetup", "-listallhardwareports"]:
                return (0, "Hardware Port: Wi-Fi\nDevice: en0\n", "")
            if cmd[:2] == ["networksetup", "-listpreferredwirelessnetworks"]:
                return (0, "Preferred networks on en0:\n\tStudent-5G\n", "")
            if cmd[:2] == ["networksetup", "-setairportnetwork"]:
                return (1, "", "Could not join")
            return (0, "", "")

        mac_auth_res = ensure_campus_wifi(
            platform="darwin",
            timeout_sec=1.0,
            force_refresh=False,
            wifi_username="CST2309001",
            wifi_password="wrong",
            run_fn=fake_mac_run,
            lookup_fn=lambda _host: "192.168.1.50",
            sleep_fn=lambda _s: None,
            enterprise_connect_fn=lambda **_kw: {"switched": False, "on_campus": False, "auth_failed": True, "error": "Wrong password"},
        )
        self.assertTrue(mac_auth_res.get("auth_failed"))

        # 7. AutoCheckinRunner only marks succeeded classes in _done_keys on partial results
        c_ok = {"settingId": "s1", "courseCode": "C1", "startClassTime": "10:00", "endClassTime": "11:00", "attendanceStatus": "0", "arrangeDate": "2026-12-10"}
        c_fail = {"settingId": "s2", "courseCode": "C2", "startClassTime": "10:00", "endClassTime": "11:00", "attendanceStatus": "0", "arrangeDate": "2026-12-10"}
        runner = ar_mod.AutoCheckinRunner(
            "u",
            "p",
            checkin_fn=lambda *_a, **_kw: (
                {
                    "status": "signed_in",
                    "results": [
                        dict(c_ok, submitted=True, verified=True),
                        dict(c_fail, submitted=False, verified=False, message="PIN required"),
                    ],
                },
                {},
            ),
            fetch_fn=lambda *_a, **_kw: {"classes": [c_ok, c_fail]},
            now_fn=lambda: ("2026-12-10", "10:05", 0, 0),
            notify_fn=lambda _t, _m: True,
        )
        runner.step()
        self.assertIn(runner._key("2026-12-10", c_ok), runner._done_keys)
        self.assertNotIn(runner._key("2026-12-10", c_fail), runner._done_keys)

        # 8. background.schedule_next_wake safely handles Unicode quotes on Windows & imminent RunAtLoad on macOS
        win_cmds = []
        with mock.patch.object(bg_mod, "_default_run", side_effect=lambda cmd: (win_cmds.append(cmd), (0, "", ""))[1]):
            ok_w = bg_mod.schedule_next_wake(
                time.time() + 3600,
                cmd=[r"C:\Users\O’Connor\Attendance.exe", "--watch"],
                platform="win32",
            )
            self.assertTrue(ok_w)
            self.assertEqual(len(win_cmds), 1)
            self.assertIn("FromBase64String", win_cmds[0][-1])
            self.assertNotIn("O’Connor", win_cmds[0][-1])

        with tempfile.TemporaryDirectory() as td:
            pl = Path(td) / "com.xmum.attendance.watch.plist"
            pl.write_text("<plist/>", encoding="utf-8")
            with mock.patch("xmum_attendance.background.subprocess.Popen"):
                changed = bg_mod.schedule_next_wake(time.time() + 30.0, cmd=["/app", "--watch"], platform="darwin", plist_path=pl)
                self.assertTrue(changed)
                self.assertIn("<key>RunAtLoad</key>\n    <true/>", pl.read_text(encoding="utf-8"))

        # 9. iOS Scriptable Wave 3 fixes (Max-Age<=0 cookie deletion, home param, compact date formatter)
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_w3 = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
const cmap = new Map([["session", "alive"], ["keep", "yes"]]);
mod.absorbResponseCookies(cmap, {{
  response: {{ headers: {{ "Set-Cookie": ["session=stale; Max-Age=0; Path=/", "other=x; max-age=-5"] }} }}
}});
assert.strictEqual(cmap.has("session"), false);
assert.strictEqual(cmap.has("other"), false);
assert.strictEqual(cmap.get("keep"), "yes");
assert.strictEqual(mod.parseShortcutParam("home").fromHome, true);
assert.strictEqual(mod.formatCompactDateIos("2026-12-17"), "Thu, 17 Dec");
"""
            proc3 = subprocess.run(["node", "-e", node_w3], capture_output=True, text=True, check=False)
            self.assertEqual(proc3.returncode, 0, f"iOS Wave 3 node tests failed:\n{proc3.stderr}\n{proc3.stdout}")

        # 10. Apple Craft UI/UX structural contracts across desktop.html, docs/index.html, docs/run.html
        desk_html = (repo_root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        self.assertIn("[hidden] { display: none !important; }", desk_html)
        self.assertIn("prefers-color-scheme: dark", desk_html)
        self.assertIn("prefers-reduced-transparency: reduce", desk_html)
        self.assertIn('id="confirm-modal"', desk_html)
        self.assertIn("elModal.inert", desk_html)

        site_html = (repo_root / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("prefers-color-scheme: dark", site_html)
        self.assertIn('data-day="stats"', site_html)
        self.assertIn("setBackgroundInert", site_html)

        run_html = (repo_root / "docs" / "run.html").read_text(encoding="utf-8")
        self.assertIn("prefers-color-scheme: dark", run_html)
        self.assertIn("safe-area-inset-top", run_html)
        self.assertIn("prefers-reduced-motion: reduce", run_html)

    def test_wave4_bug_hunt_regressions(self):
        """Regression suite for all 33 Wave 4 bugs across Python, Desktop, Web, iOS, and Termux."""
        import importlib.util
        import http.client
        import xmum_attendance.autorunner as ar_mod
        import xmum_attendance.background as bg_mod
        import xmum_attendance.client as client_mod
        import xmum_attendance.credentials as creds_mod
        import xmum_attendance.room_ap as rap_mod
        import xmum_attendance.srun as srun_mod
        import xmum_attendance.updater as upd_mod
        import xmum_attendance.wifi as wifi_mod
        from xmum_attendance.desktop_bridge import DesktopController

        repo_root = Path(__file__).resolve().parent.parent

        # 1. background.py: AbandonProcessGroup in plist, load -w fallback, clean PyInstaller env
        plist_xml = bg_mod.build_macos_plist(["/app", "--watch"], Path("/tmp/w.log"))
        self.assertIn("<key>AbandonProcessGroup</key>\n    <true/>", plist_xml)
        with mock.patch.dict(os.environ, {"_PYI_ARCHIVE_FILE": "/x", "_MEIPASS2": "/tmp/m", "KEEP_ME": "1"}):
            cleaned = bg_mod._clean_relaunch_env()
            self.assertEqual(cleaned.get("PYINSTALLER_RESET_ENVIRONMENT"), "1")
            self.assertNotIn("_PYI_ARCHIVE_FILE", cleaned)
            self.assertNotIn("_MEIPASS2", cleaned)
            self.assertEqual(cleaned.get("KEEP_ME"), "1")
        with tempfile.TemporaryDirectory() as td:
            pl = Path(td) / "com.xmum.attendance.watch.plist"
            pl.write_text("<plist/>", encoding="utf-8")
            popens = []
            with mock.patch("xmum_attendance.background.subprocess.Popen", side_effect=lambda cmd, **kw: popens.append(cmd)):
                bg_mod.schedule_next_wake(time.time() + 600, cmd=["/app", "--watch"], platform="darwin", plist_path=pl)
            self.assertTrue(popens and "launchctl load -w" in popens[0][-1])

        # 2. updater.py: cmd /d /c call for parens paths, PYINSTALLER_RESET_ENVIRONMENT, .old swap, .tmp cleanup
        with tempfile.TemporaryDirectory() as td:
            paren_dir = Path(td) / "Program Files (x86)"
            paren_dir.mkdir()
            exe_p = paren_dir / "XMUM-Attendance-Windows.exe"
            staged_p = paren_dir / "XMUM-Attendance-Windows.exe.new"
            exe_p.write_bytes(b"MZ" + b"\x00" * 64)
            staged_p.write_bytes(b"MZ" + b"\x00" * 64)
            pop_calls = []
            with (
                mock.patch.dict(os.environ, {"_PYI_APPLICATION_HOME_DIR": "C:\\tmp\\_MEI1"}),
                mock.patch("xmum_attendance.updater.subprocess.Popen", side_effect=lambda cmd, **kw: pop_calls.append((cmd, kw))),
            ):
                upd_mod.commit_staged_update(
                    {"status": "staged", "mode": "windows_exe", "exe_path": str(exe_p), "staged_exe": str(staged_p)},
                    relaunch=True,
                )
            self.assertEqual(pop_calls[0][0][:4], ["cmd", "/d", "/c", "call"])
            self.assertEqual(pop_calls[0][1]["env"].get("PYINSTALLER_RESET_ENVIRONMENT"), "1")
            self.assertNotIn("_PYI_APPLICATION_HOME_DIR", pop_calls[0][1]["env"])
            bat_txt = (paren_dir / "_xmum_update.bat").read_text(encoding="utf-8")
            self.assertIn('set "PYINSTALLER_RESET_ENVIRONMENT=1"', bat_txt)
            self.assertIn('set "OLD=%DST%.old"', bat_txt)

        # 3. wifi.py: _wait_for_campus_network ignores transient 169.254/stale IP unless abort_on_non_campus_ip=True
        ips = iter(["169.254.10.2", "192.168.1.5", "10.68.10.9"])
        ok_wait, last_ip, wrong = wifi_mod._wait_for_campus_network(
            timeout=5.0,
            lookup_fn=lambda _h: "10.68.102.2",
            sleep_fn=lambda _s: None,
            iface_ip_fn=lambda: next(ips, "10.68.10.9"),
            poll_interval=0.2,
        )
        self.assertTrue(ok_wait)
        self.assertEqual(last_ip, "10.68.102.2")
        self.assertFalse(wrong)
        ok_abort, _, wrong_abort = wifi_mod._wait_for_campus_network(
            timeout=5.0,
            lookup_fn=lambda _h: "10.68.102.2",
            sleep_fn=lambda _s: None,
            iface_ip_fn=lambda: "192.168.1.5",
            poll_interval=0.2,
            abort_on_non_campus_ip=True,
        )
        self.assertFalse(ok_abort)
        self.assertTrue(wrong_abort)

        # Open 'Student' forget_and_reauth with target_bssids must NOT claim reauthenticated=True if Srun fails
        res_open_fail = wifi_mod.ensure_campus_wifi(
            platform="darwin",
            preferred_ssid="Student",
            forget_and_reauth=True,
            target_bssids=["aa:bb:cc:dd:ee:01"],
            wifi_username="CST2309001",
            wifi_password="pw",
            lookup_fn=lambda _h: "10.68.102.2",
            run_fn=lambda cmd: (0, "Hardware Port: Wi-Fi\nDevice: en0\n", "") if "-listallhardwareports" in cmd else (0, "Current Wi-Fi Network: Student\n", ""),
            sleep_fn=lambda _s: None,
            targeted_connect_fn=lambda **_kw: {"switched": True, "on_campus": True, "ssid": "Student", "targeted": True},
            srun_login_fn=lambda *_a, **_kw: {"ok": False, "portal_unreachable": True, "error": "timeout"},
        )
        self.assertFalse(res_open_fail.get("reauthenticated"))
        self.assertFalse(res_open_fail.get("srun_authenticated"))

        # 4. srun.py: E2620 is concurrent/already-online conflict, NOT auth_failed
        self.assertFalse(srun_mod._is_srun_auth_error({"ecode": "E2620", "error": "E2620", "error_msg": "Already online"}))
        srun_calls = {"login": 0, "logout": 0}
        def fake_srun_get(url, _timeout):
            if "rad_user_info" in url:
                return 'cb({"error":"not_online_error","client_ip":"10.68.1.5"})'
            if "get_challenge" in url:
                return 'cb({"challenge":"tok123","client_ip":"10.68.1.5"})'
            if "action=logout" in url or "/cgi-bin/rad_user_dm" in url:
                srun_calls["logout"] += 1
                return 'cb({"error":"ok"})'
            if "action=login" in url:
                srun_calls["login"] += 1
                if srun_calls["login"] == 1:
                    return 'cb({"ecode":"E2620","error":"E2620","error_msg":"Already online"})'
                return 'cb({"error":"ok","suc_msg":"login_ok","client_ip":"10.68.1.5","username":"CST2309001"})'
            return 'cb({})'
        srun_res = srun_mod.ensure_srun_portal_login("CST2309001", "pw", get_fn=fake_srun_get, sleep_fn=lambda _s: None)
        self.assertTrue(srun_res.get("ok"))
        self.assertGreaterEqual(srun_calls["logout"], 1)
        self.assertEqual(srun_calls["login"], 2)

        # 5. room_ap.py: send_active_heartbeat preserves concurrent fields; MacOSWifiObserver stops rapidly
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "install.json"
            def fake_post(_u, _p, _t):
                # Simulate another thread adding a field while HTTP request is in flight
                d = json.loads(st_path.read_text(encoding="utf-8"))
                d["concurrentField"] = "kept"
                st_path.write_text(json.dumps(d), encoding="utf-8")
                return 200, {}
            hb = rap_mod.send_active_heartbeat(state_path=st_path, post_fn=fake_post, force=True)
            self.assertTrue(hb.get("sent"))
            saved_st = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_st.get("concurrentField"), "kept")
            self.assertIn("lastHeartbeatAt", saved_st)

        if sys.platform == "darwin":
            obs = rap_mod.MacOSWifiObserver(lambda: None)
            obs.start(timeout=1.5)
            t0 = time.monotonic()
            obs.stop(timeout=2.0)
            self.assertLess(time.monotonic() - t0, 1.8)

        # 6. autorunner.py: status="signed_in" with failed results does NOT notify or return 0.0 delay
        notifs = []
        c_open = {"courseCode": "CST101", "courseName": "Alg", "startClassTime": "10:00", "endClassTime": "12:00", "settingId": "s1", "studentCourseSign": "1", "attendanceStatus": "0"}
        runner_no_mark = ar_mod.AutoCheckinRunner(
            "u",
            "p",
            checkin_fn=lambda *_a, **_kw: ({"status": "signed_in", "results": [dict(c_open, submitted=False, verified=False)]}, {}),
            fetch_fn=lambda *_a, **_kw: {"classes": [c_open]},
            now_fn=lambda: ("2026-12-10", "10:05", 0, 0),
            notify_fn=lambda t, m: notifs.append((t, m)) or True,
            active_interval=30.0,
        )
        st_name, delay_sec = runner_no_mark.step()
        self.assertEqual(st_name, "active")
        self.assertEqual(delay_sec, 30.0)
        self.assertEqual(notifs, [])

        # 7. client.py: statusCode/data checks, explicit semester_id retry preservation, back-to-back grace fix
        with mock.patch.object(client_mod, "acad_request", return_value={"meta": {"statusCode": 401, "message": "Unauthorized"}, "data": None}):
            with self.assertRaises(client_mod.PortalError):
                client_mod.fetch_semester_classes({"auth_token": "t"}, semester_id="2026/09")
            with self.assertRaises(client_mod.PortalError):
                client_mod.fetch_course_attendance_records({"auth_token": "t"}, semester_id="2026/09")

        seen_sems = []
        def fake_daily(_sess, *, date_iso=None, semester_id=None, now=None):
            seen_sems.append(semester_id)
            if len(seen_sems) == 1:
                raise client_mod.PortalError("401 expired")
            return []
        with (
            mock.patch.object(client_mod, "fetch_daily_classes", side_effect=fake_daily),
            mock.patch.object(client_mod, "fetch_current_semester", return_value="WRONG/SEM"),
        ):
            out_day = client_mod.fetch_classes_for_date(
                "u", "p", date_iso="2026-12-10", session={"auth_token": "old"}, semester_id="2026/04",
                login_fn=lambda _u, _p: {"auth_token": "new"},
            )
            self.assertEqual(out_day["semester_id"], "2026/04")
            self.assertEqual(seen_sems, ["2026/04", "2026/04"])

        # Back-to-back class at 11:02: prior 09:00-11:00 signed (+5m grace), current 11:00-13:00 unsigned not open yet -> none_open (NOT already_signed_in!)
        b2b_classes = [
            {"arrangeDate": "2026-12-10", "courseCode": "CST101", "startClassTime": "09:00", "endClassTime": "11:00", "attendanceStatus": "1", "signInStatus": "1"},
            {"arrangeDate": "2026-12-10", "courseCode": "CST102", "startClassTime": "11:00", "endClassTime": "13:00", "attendanceStatus": "0", "signInStatus": "0", "isEnd": False},
        ]
        res_b2b = client_mod.run_attendance_checkin(
            "u", "p",
            now=dt.datetime(2026, 12, 10, 11, 2, tzinfo=dt.timezone(dt.timedelta(hours=8))),
            prefetched={"date_iso": "2026-12-10", "semester_id": "2026/09", "classes": b2b_classes, "session": {"auth_token": "t"}},
        )
        self.assertEqual(res_b2b["status"], "none_open")

        # 8. credentials.py: offline cache preserves week, isEnd, teacherMarkedAbsentLocked
        san = creds_mod._sanitize_cached_class({"courseCode": "CST101", "week": "14", "isEnd": True, "teacherMarkedAbsentLocked": True})
        self.assertEqual(san["week"], "14")
        self.assertTrue(san["isEnd"])
        self.assertTrue(san["teacherMarkedAbsentLocked"])

        # 9. desktop_bridge.py: offline hydration refreshed by live semester index, watcher guards, cancel seed_open=True
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        today_iso = client_mod.get_kl_now()[0]
        tmrw_iso = client_mod.offset_date_iso(today_iso, 1)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_schedule_cache_fn=lambda _u: {
                "semesterId": "2026/09",
                "calendar": {"semesterId": "2026/09", "currentWeek": 1, "weeksByDate": {today_iso: 14, tmrw_iso: 14}},
                "days": {tmrw_iso: [{"arrangeDate": tmrw_iso, "courseCode": "STALE101", "startClassTime": "09:00"}]},
            },
            enable_background_threads=False,
        )
        ctrl._hydrate_offline_cache("CST2309001")
        self.assertEqual(ctrl._current_week_label(), "W14")
        self.assertTrue(ctrl._calendar_cache.get("_offline"))
        with ctrl._cond:
            ctrl._index_semester_classes_locked([{"arrangeDate": tmrw_iso, "courseCode": "LIVE202", "startClassTime": "10:00"}])
        self.assertEqual(ctrl._schedule_cache[tmrw_iso]["classes"][0]["courseCode"], "LIVE202")
        self.assertFalse(ctrl._schedule_cache[tmrw_iso].get("offline", False))

        with ctrl._cond:
            ctrl._checkin_in_flight = True
        self.assertEqual(ctrl._handle_watcher_open([c_open], [c_open]), "noop")
        with ctrl._cond:
            ctrl._checkin_in_flight = False
            ctrl._view = {"screen": "login"}
        self.assertEqual(ctrl._handle_watcher_open([c_open], [c_open]), "noop")

        seed_flags = []
        ctrl._start_watcher = lambda *, seed_open=False: seed_flags.append(seed_open)
        with ctrl._cond:
            ctrl._previous_view = {"screen": "today", "dateIso": today_iso}
            ctrl._previous_user = "CST2309001"
            ctrl._active_user_cache = "CST2309001"
        ctrl.handle_action({"action": "cancel_account_switch"})
        self.assertEqual(seed_flags, [True])

        # 10. iOS build_shortcut.py passes ExtensionInput "source" & Scriptable trims it
        bs_spec = importlib.util.spec_from_file_location("build_shortcut_w4", repo_root / "mobile" / "ios" / "build_shortcut.py")
        bs_mod = importlib.util.module_from_spec(bs_spec)
        bs_spec.loader.exec_module(bs_mod)
        wf = bs_mod.build_shortcut_dict()
        dict_act = next(a for a in wf["WFWorkflowActions"] if a.get("WFWorkflowActionIdentifier") == "is.workflow.actions.dictionary")
        dict_keys = [it["WFKey"]["Value"]["string"] for it in dict_act["WFWorkflowActionParameters"]["WFItems"]["Value"]["WFDictionaryFieldValueItems"]]
        self.assertIn("source", dict_keys)
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            proc4 = subprocess.run(
                ["node", "-e", f'const a=require("assert"),m=require({json.dumps(str(ios_script))});a.strictEqual(m.parseShortcutParam({{source:" home "}}).fromHome,true);'],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc4.returncode, 0, proc4.stderr)

        # 11. android_checkin.py retries TimeoutError / HTTPException and rejects HTML 502 cleanly
        ac_spec = importlib.util.spec_from_file_location("android_checkin_w4", repo_root / "mobile" / "android" / "android_checkin.py")
        ac_mod = importlib.util.module_from_spec(ac_spec)
        ac_spec.loader.exec_module(ac_mod)
        attempts = {"n": 0}
        class FakeOpener:
            def open(self, _req, timeout=15):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise TimeoutError("timed out")
                if attempts["n"] == 2:
                    raise http.client.RemoteDisconnected("closed")
                class R:
                    status = 200
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def read(self): return b'{"ok":true}'
                return R()
        with mock.patch.object(ac_mod.time, "sleep"):
            st_ac, raw_ac = ac_mod._open_req(FakeOpener(), "https://example.test", retries=3)
        self.assertEqual((st_ac, raw_ac), (200, b'{"ok":true}'))
        with self.assertRaises(RuntimeError) as ctx_502:
            ac_mod._parse_json_resp(502, b"<html>Bad Gateway</html>", "Class schedule query")
        self.assertIn("HTTP 502", str(ctx_502.exception))

        # 12. Dark Mode CSS tokenization & monochrome-only icon inversion
        site_html = (repo_root / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn(".plat-ic, .chip-ic {\n        filter: invert(1)", site_html)
        self.assertIn(".plat-ic--apple,\n      .plat-ic--ios,\n      .chip-ic--apple,\n      .chip-ic--ios {", site_html)
        self.assertIn("--seg-thumb: #2a3346;", site_html)
        desk_html = (repo_root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        self.assertIn("--toast-bg: rgba(30, 37, 51, 0.96);", desk_html)
        self.assertIn("--seg-thumb: #2a3346;", desk_html)
        run_html = (repo_root / "docs" / "run.html").read_text(encoding="utf-8")
        self.assertGreater(run_html.rindex("background: #134e37;"), run_html.index("background: #d1f0e1;"))

    def test_wave5_bug_hunt_and_architecture_regressions(self):
        """Regression suite for Wave 5 bug fixes, dead-code removals, and shared architecture."""
        import http.client
        import importlib.util
        import xmum_attendance._platform as plat_mod
        import xmum_attendance.app as app_mod
        import xmum_attendance.autorunner as ar_mod
        import xmum_attendance.client as client_mod
        import xmum_attendance.credentials as creds_mod
        import xmum_attendance.desktop_bridge as bridge_mod
        import xmum_attendance.notifier as notif_mod
        import xmum_attendance.updater as upd_mod

        repo_root = Path(__file__).resolve().parent.parent

        # 1. Shared _platform primitives (UTF-8-safe run_cmd, HH:MM:SS parsing, atomic JSON, campus SSID)
        self.assertEqual(plat_mod.parse_hhmm_minutes("09:30:45"), 570)
        self.assertTrue(plat_mod.is_campus_ssid("Student-5G"))
        self.assertFalse(plat_mod.is_campus_ssid("Student@APU"))
        seen_kw = {}
        with mock.patch("xmum_attendance._platform.subprocess.run") as m_run:
            m_run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
            plat_mod.run_cmd(["echo", "hi"], timeout=5)
            seen_kw.update(m_run.call_args.kwargs)
        self.assertEqual(seen_kw.get("errors"), "replace")
        self.assertTrue(seen_kw.get("text"))

        # 2. updater.py: rollback-safe Windows .bat swap + IncompleteRead retry + dead _ps_single_quote removed
        self.assertFalse(hasattr(upd_mod, "_ps_single_quote"))
        self.assertTrue(upd_mod.is_transient_network_error(http.client.IncompleteRead(b"abc", 100)))
        self.assertIn("interrupted", upd_mod.format_update_error(http.client.IncompleteRead(b"abc", 100)).lower())
        with tempfile.TemporaryDirectory() as td:
            p_td = Path(td)
            exe_p = p_td / "XMUM-Attendance-Windows.exe"
            src_p = p_td / "XMUM-Attendance-Windows.exe.new"
            exe_p.write_bytes(b"MZ" + b"\x00" * 64)
            src_p.write_bytes(b"MZ" + b"\x00" * 64)
            with mock.patch("xmum_attendance.updater.subprocess.Popen"):
                upd_mod.commit_staged_update(
                    {"status": "staged", "mode": "windows_exe", "exe_path": str(exe_p), "staged_exe": str(src_p)},
                    relaunch=True,
                )
            bat = (p_td / "_xmum_update.bat").read_text(encoding="utf-8")
            self.assertIn('if exist "!DST!" if exist "!OLD!" del /F /Q "!OLD!"', bat)
            self.assertIn('if not exist "!DST!" if exist "!OLD!" move /Y "!OLD!" "!DST!"', bat)

        # 3. client.py: non-dict JSON -> PortalError, teacherMarkedAbsentLocked badge & grace guard, no dead opener
        self.assertFalse(hasattr(client_mod, "_NoRedirectHandler"))
        self.assertFalse(hasattr(client_mod.HttpTransport(), "opener"))
        fake_tr = mock.Mock()
        fake_tr.request.return_value = (200, {}, b"[]")
        with self.assertRaises(client_mod.PortalError):
            client_mod.acad_request({"transport": fake_tr, "auth_token": "tok"}, "/api/test")

        locked_cls = {
            "arrangeDate": "2026-12-10", "courseCode": "CST102", "startClassTime": "11:00", "endClassTime": "13:00",
            "attendanceStatus": "0", "signInStatus": "0", "teacherMarkedAbsentLocked": True, "isEnd": False,
        }
        self.assertEqual(client_mod.classify_class_badge(locked_cls, 0, today_iso="2026-12-10", now_hhmm="11:30"), ("Absent", "danger", False))
        # Signed 09:00-11:00 + locked/cancelled 11:00-13:00 at 11:02 -> still reports already_signed_in
        signed_prev = {"arrangeDate": "2026-12-10", "courseCode": "CST101", "startClassTime": "09:00", "endClassTime": "11:00", "attendanceStatus": "1", "signInStatus": "1"}
        res_locked = client_mod.run_attendance_checkin(
            "u", "p",
            now=dt.datetime(2026, 12, 10, 11, 2, tzinfo=dt.timezone(dt.timedelta(hours=8))),
            prefetched={"date_iso": "2026-12-10", "semester_id": "2026/09", "classes": [signed_prev, locked_cls], "session": {"auth_token": "t"}},
        )
        self.assertEqual(res_locked["status"], "already_signed_in")

        # 4. autorunner & notifier skip teacherMarkedAbsentLocked classes (no tight 8s polling)
        self.assertEqual(ar_mod.pending_classes([locked_cls], 690, today_iso="2026-12-10", now_hhmm="11:30"), [])
        delay_locked, _ = notif_mod.compute_next_poll_delay([locked_cls], "11:30", today_iso="2026-12-10", active_interval=8.0, day_done_interval=10800.0)
        self.assertGreater(delay_locked, 8.0)

        # 5. Server RoomAPStore.lookup_bssid matches dual-band sibling BSSIDs in same 32-MAC physical AP block
        with tempfile.TemporaryDirectory() as td:
            store = RoomAPStore(Path(td) / "aps.sqlite3")
            try:
                store.report("A1#201", "bc:62:0e:09:fe:55", ssid="Student-5G", band="5 GHz")
                res_sib = store.lookup_bssid("bc:62:0e:09:fe:41")
                self.assertEqual(len(res_sib["matches"]), 1)
                self.assertEqual(res_sib["matches"][0]["roomName"], "A1#201")
                res_other = store.lookup_bssid("bc:62:0e:09:fe:61")
                self.assertEqual(res_other["matches"], [])
            finally:
                store.close()

        # 6. desktop_bridge & app dead-code removal + _today_idle_status open count
        self.assertFalse(hasattr(app_mod, "_prepare_campus_connection"))
        open_cls = {
            "arrangeDate": client_mod.get_kl_now()[0], "courseCode": "CST101", "startClassTime": "00:01", "endClassTime": "23:59",
            "settingId": "sid1", "studentCourseSign": "1", "attendanceStatus": "0", "signInStatus": "0",
        }
        self.assertEqual(bridge_mod._today_idle_status([open_cls]), "1 open")

        # 7. macOS Keychain load prefers Keychain secret over stale legacy .env file
        kc_store = {("xmum-attendance", "CST2309001"): "xmum-b64:" + __import__("base64").b64encode(b"NEW_PASS").decode()}
        def fake_sec(args, stdin_text=None):
            if args[:2] == ["find-generic-password", "-s"] and "-a" in args:
                acct = args[args.index("-a") + 1]
                val = kc_store.get((args[2], acct))
                return (0, val + "\n", "") if val else (44, "", "not found")
            return 1, "", "unsupported"
        with tempfile.TemporaryDirectory() as td:
            legacy = Path(td) / ".xmum-attendance.env"
            creds_mod.save_credentials("CST2309001", "OLD_STALE_PASS", platform="darwin", posix_path=legacy, use_keychain=False)
            u_kc, p_kc = creds_mod.load_credentials(env={}, platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_sec)
            self.assertEqual((u_kc, p_kc), ("CST2309001", "NEW_PASS"))
            self.assertFalse(legacy.exists())

        # 8. docs/index.html Dark Mode hover & Safari compatibility + openSheet rAF guard
        site_html = (repo_root / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("box-shadow: var(--shadow-icon);", site_html)
        self.assertIn("background: var(--win-btn-hover);", site_html)
        self.assertIn("if (!activeSheetKey) return;", site_html)
        self.assertNotIn("      @media (hover: hover)", site_html)

        # 9. iOS Scriptable back-to-back grace window does NOT poison Room-AP
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_w5 = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
(async () => {{
  const reported = [];
  const res = await mod.executeAttendanceFlow(
    {{ ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:02", signalPct: 90 }},
    {{
      creds: {{ username: "CST2309001", password: "pw" }},
      interactive: false,
      nowDate: () => new Date("2026-12-10T11:02:00+08:00"),
      loginCas: async () => ({{ authToken: "t", cookies: new Map(), extraHeaders: {{}} }}),
      fetchSemester: async () => "2026/09",
      fetchClasses: async () => [
        {{ arrangeDate: "2026-12-10", courseCode: "CST101", roomName: "A1#101", startClassTime: "09:00", endClassTime: "11:00", attendanceStatus: "1", signInStatus: "1" }},
        {{ arrangeDate: "2026-12-10", courseCode: "CST102", roomName: "B1#202", startClassTime: "11:00", endClassTime: "13:00", attendanceStatus: "0", signInStatus: "0", isEnd: false }},
      ],
      loadCache: () => ({{}}),
      saveCache: () => {{}},
      postRoomAp: async (_u, body) => {{ reported.push(body); return {{ status: 200 }}; }},
      notify: async () => {{}},
    }}
  );
  assert.strictEqual(res.outcome, "no_open_class");
  assert.deepStrictEqual(reported, []);
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            proc5 = subprocess.run(["node", "-e", node_w5], capture_output=True, text=True, check=False)
            self.assertEqual(proc5.returncode, 0, f"iOS Wave 5 node test failed:\n{proc5.stderr}\n{proc5.stdout}")

        # 10. android_checkin.py termux_notify enforces timeout and never raises on TimeoutExpired
        ac_spec = importlib.util.spec_from_file_location("android_checkin_w5", repo_root / "mobile" / "android" / "android_checkin.py")
        ac_mod = importlib.util.module_from_spec(ac_spec)
        ac_spec.loader.exec_module(ac_mod)
        timeouts_seen = []
        def fake_subproc(cmd, **kw):
            timeouts_seen.append(kw.get("timeout"))
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 4))
        with (
            mock.patch.object(ac_mod.shutil, "which", return_value="/usr/bin/termux-notification"),
            mock.patch.object(ac_mod.subprocess, "run", side_effect=fake_subproc),
        ):
            ac_mod.termux_notify("Title", "Body")
        self.assertTrue(timeouts_seen and all(t == 4 for t in timeouts_seen))

    def test_wave6_bug_hunt_and_architecture_regressions(self):
        """Regression suite for Wave 6 bug fixes, dead-code removal, and architectural cleanups."""
        import xmum_attendance._platform as plat_mod
        import xmum_attendance.app as app_mod
        import xmum_attendance.autorunner as ar_mod
        import xmum_attendance.background as bg_mod
        import xmum_attendance.client as client_mod
        import xmum_attendance.credentials as creds_mod
        import xmum_attendance.desktop_bridge as bridge_mod
        import xmum_attendance.notifier as notif_mod
        import xmum_attendance.room_ap as rap_mod
        import xmum_attendance.updater as upd_mod
        import xmum_attendance.wifi as wifi_mod
        from server.ap_registry_server import normalize_bssid as srv_norm_bssid

        repo_root = Path(__file__).resolve().parent.parent

        # 1. Unpadded macOS/Apple ether_ntoa MAC octets parsed in _platform, room_ap, and server
        self.assertEqual(plat_mod.normalize_bssid("bc:62:e:9:fe:41"), "bc:62:0e:09:fe:41")
        self.assertEqual(srv_norm_bssid("bc:62:e:9:fe:41"), "bc:62:0e:09:fe:41")
        parsed_mac = rap_mod.parse_macos_wifi_summary("SSID : Student-5G\nBSSID : bc:62:e:9:fe:41\n")
        self.assertEqual(parsed_mac["bssid"], "bc:62:0e:09:fe:41")
        self.assertFalse(parsed_mac["redacted"])
        self.assertIsNone(plat_mod.parse_hhmm_minutes("-1:30"))
        self.assertIsNone(plat_mod.parse_hhmm_minutes("25:00"))
        self.assertEqual(plat_mod.parse_hhmm_minutes("09:05"), 545)

        # 2. Windows .bat updater guards !DST! existence + passes XMUM_UPD_BAT env var + endlocal before del
        with tempfile.TemporaryDirectory() as td:
            amp_dir = Path(td) / "A&B!Dir"
            amp_dir.mkdir()
            exe_p = amp_dir / "XMUM-Attendance-Windows.exe"
            staged_p = amp_dir / "XMUM-Attendance-Windows.exe.new"
            exe_p.write_bytes(b"MZ" + b"\x00" * 64)
            staged_p.write_bytes(b"MZ" + b"\x00" * 64)
            pop_calls = []
            with mock.patch("xmum_attendance.updater.subprocess.Popen", side_effect=lambda cmd, **kw: pop_calls.append((cmd, kw))):
                upd_mod.commit_staged_update(
                    {"status": "staged", "mode": "windows_exe", "exe_path": str(exe_p), "staged_exe": str(staged_p)},
                    relaunch=True,
                )
            bat_bytes = (amp_dir / "_xmum_update.bat").read_bytes()
            bat = bat_bytes.decode("utf-8")
            self.assertNotIn(b"\r\r\n", bat_bytes)
            self.assertIn('set "SWAP_OK=0"', bat)
            self.assertIn('if not errorlevel 1 if exist "!DST!" set "SWAP_OK=1"', bat)
            self.assertIn('if exist "!DST!" if exist "!OLD!" del /F /Q "!OLD!"', bat)
            self.assertIn(b'endlocal\r\ndel "%~f0"', bat_bytes)
            self.assertEqual(pop_calls[0][0], ["cmd", "/d", "/c", "call", "%XMUM_UPD_BAT%"])
            self.assertEqual(pop_calls[0][1]["env"]["XMUM_UPD_BAT"], str(amp_dir / "_xmum_update.bat"))

        # 3. macOS Keychain sibling migration & switch_saved_account prefer Keychain over stale .env
        kc = {
            ("xmum-attendance", "CST2309001"): "xmum-b64:" + __import__("base64").b64encode(b"NEW_KC_1").decode(),
            ("xmum-attendance", "AIT2309002"): "xmum-b64:" + __import__("base64").b64encode(b"NEW_KC_2").decode(),
        }
        def fake_kc(args, stdin_text=None):
            if args[:2] == ["find-generic-password", "-s"] and "-a" in args:
                acct = args[args.index("-a") + 1]
                val = kc.get((args[2], acct))
                return (0, val + "\n", "") if val else (44, "", "not found")
            if args[:2] == ["delete-generic-password", "-s"]:
                acct = args[args.index("-a") + 1] if "-a" in args else ""
                kc.pop((args[2], acct), None)
                return 0, "", ""
            if args == ["-i"] and stdin_text:
                m = re.search(r'-a "([^"]+)" -s "([^"]+)" -X ([0-9a-fA-F]+)', stdin_text)
                if m:
                    kc[(m.group(2), m.group(1))] = bytes.fromhex(m.group(3)).decode("utf-8")
                    return 0, "", ""
            return 1, "", "err"

        with tempfile.TemporaryDirectory() as td:
            legacy = Path(td) / ".xmum-attendance.env"
            creds_mod.save_credentials("CST2309001", "STALE_1", platform="darwin", posix_path=legacy, use_keychain=False)
            creds_mod.save_credentials("AIT2309002", "STALE_2", platform="darwin", posix_path=legacy, use_keychain=False)
            sw_u, sw_p = creds_mod.switch_saved_account(
                "AIT2309002", platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_kc
            )
            self.assertEqual((sw_u, sw_p), ("AIT2309002", "NEW_KC_2"))
            # Saving a 3rd account must NOT overwrite CST2309001's newer Keychain password with STALE_1
            creds_mod.save_credentials("SWE2309003", "PASS_3", platform="darwin", posix_path=legacy, use_keychain=True, security_run_fn=fake_kc)
            self.assertEqual(creds_mod._decode_keychain_secret(kc[("xmum-attendance", "CST2309001")]), "NEW_KC_1")

        # 4. HttpTransport never retries TimeoutError as a stale keep-alive socket
        transport = client_mod.HttpTransport()
        checkout_calls = []
        class _TimeoutConn:
            def request(self, *a, **kw):
                raise TimeoutError("timed out")
            def close(self):
                pass
        def fake_checkout(scheme, host, port, force_new=False):
            checkout_calls.append(force_new)
            return _TimeoutConn(), (not force_new)
        with mock.patch.object(transport, "_checkout", side_effect=fake_checkout):
            with self.assertRaises(client_mod.PortalError):
                transport.request("https://acad.xmu.edu.my/test", method="POST", data=b"{}")
        self.assertEqual(len(checkout_calls), 1)

        # 5. should_skip_wifi_refresh checks primary prioritized open class (not older grace-window room)
        c_new = {"arrangeDate": "2026-12-10", "courseCode": "CST102", "roomName": "B1#202", "startClassTime": "12:00", "endClassTime": "14:00", "settingId": "s2", "studentCourseSign": "1", "attendanceStatus": "0", "signInStatus": "0"}
        c_old = {"arrangeDate": "2026-12-10", "courseCode": "CST101", "roomName": "A1#101", "startClassTime": "10:00", "endClassTime": "12:00", "settingId": "s1", "studentCourseSign": "1", "attendanceStatus": "0", "signInStatus": "0"}
        with mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-10", "12:01", 2026, 12)):
            skip_b2b, _ = wifi_mod.should_skip_wifi_refresh(
                [c_old, c_new],
                lookup_fn=lambda _: "10.68.102.2",
                check_ap_fn=lambda room, sync_enabled=True: {"status": "matched" if room == "A1#101" else "different_ap"},
                platform="win32",
            )
        self.assertFalse(skip_b2b)

        # 6. AutoCheckinRunner transient empty schedule raises PortalError instead of silently going idle
        fetch_seq = iter([
            {"classes": [c_new], "session": {}, "semester_id": "2026/09"},
            {"classes": [], "session": {}, "semester_id": "2026/09"},
        ])
        runner = ar_mod.AutoCheckinRunner(
            "u", "p",
            checkin_fn=lambda *a, **kw: ({"status": "none_open"}, {}),
            fetch_fn=lambda *a, **kw: next(fetch_seq),
            now_fn=lambda: ("2026-12-10", "11:00", 2026, 12),
        )
        st1, _ = runner.step()
        self.assertEqual(st1, "wait")
        with self.assertRaises(client_mod.PortalError):
            runner.step()

        # 7. AttendanceWatcher stopped mid-poll never emits callbacks; _next_error_delay passes today_iso
        cb_hits = []
        watcher = notif_mod.AttendanceWatcher(
            "u", "p",
            check_fn=lambda u, p, status_only=True: (watcher.stop() or {"date_iso": "2026-12-10", "classes": [c_new]}),
            on_open_classes=lambda n, a: cb_hits.append("open"),
            on_status_update=lambda o: cb_hits.append("status"),
            notify_fn=lambda t, b: cb_hits.append("notify") or True,
            now_fn=lambda: ("2026-12-10", "12:05", 2026, 12),
        )
        watcher.poll_once()
        self.assertEqual(cb_hits, [])

        # 8. DesktopController tags disk-hydrated stats _offline and refreshes live; schedule_next_wake restores RunAtLoad=true
        with tempfile.TemporaryDirectory() as td:
            pl = Path(td) / "com.xmum.attendance.watch.plist"
            pl.write_text("<plist/>", encoding="utf-8")
            cmds = []
            with mock.patch("xmum_attendance.background.subprocess.Popen", side_effect=lambda cmd, **kw: cmds.append(cmd)):
                bg_mod.schedule_next_wake(time.time() + 1800, cmd=["/app", "--watch"], platform="darwin", plist_path=pl)
            self.assertTrue(cmds and "<true/>" in cmds[0][-1])

        # 9. desktop.html Dark Mode contrast + offline badges + docs/index.html global [hidden]
        desk_html = (repo_root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        self.assertIn("Offline · cached", desk_html)
        self.assertIn("if (elShell) elShell.inert = true;", desk_html)
        self.assertNotIn("background: var(--action);\n      opacity: 0;", desk_html)
        site_html = (repo_root / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("[hidden] {\n      display: none !important;\n    }", site_html)
        self.assertIn("if (!activeSheetKey || sheet.hidden) return;", site_html)
        self.assertFalse(hasattr(app_mod, "Path"))
        self.assertFalse(hasattr(bridge_mod, "is_class_ended"))

        # 10. iOS assertAcadMetaOk handles meta:null & classifyClassBadge handles teacherMarkedAbsentLocked
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_w6 = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
assert.deepStrictEqual(mod.assertAcadMetaOk({{ meta: null, data: {{ records: [{{ id: 1 }}] }} }}, "test"), [{{ id: 1 }}]);
const locked = {{ arrangeDate: "2026-12-10", startClassTime: "10:00", endClassTime: "12:00", attendanceStatus: "0", signInStatus: "0", teacherMarkedAbsentLocked: true }};
assert.strictEqual(mod.classifyClassBadge(locked, 0, {{ dateISO: "2026-12-10", timeHHMM: "11:00" }}).label, "Absent");
assert.strictEqual(mod.classifyClassBadge(locked, 0, {{ dateISO: "2026-12-10", timeHHMM: "11:00" }}).tone, "danger");
"""
            proc6 = subprocess.run(["node", "-e", node_w6], capture_output=True, text=True, check=False)
            self.assertEqual(proc6.returncode, 0, f"iOS Wave 6 node test failed:\n{proc6.stderr}\n{proc6.stdout}")

    def test_desktop_fast_signin_optimizations(self):
        import argparse
        import http.client
        import socket
        import xmum_attendance.app as app_mod
        import xmum_attendance.client as client_mod
        import xmum_attendance.credentials as creds_mod
        import xmum_attendance.desktop_bridge as bridge_mod
        import xmum_attendance.room_ap as room_ap_mod
        import xmum_attendance.srun as srun_mod
        import xmum_attendance.wifi as wifi_mod

        # 1. Persisted portal session cache: save/load/TTL/semester fallback/clear
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "portal_session.json"
            base_t = 1_770_000_000.0
            payload = {
                "auth_token": "tok-abc-123",
                "cookies": [{"name": "JSESSIONID", "value": "sid-9", "domain": "acad.xmu.edu.my", "path": "/"}],
                "extra_headers": {"X-Custom": "1"},
            }
            creds_mod.save_portal_session("cst2309001", payload, semester_id="2026/09", cache_path=sp, platform="darwin", now_ts=base_t)
            # Fresh hit (<4h): full session + semester
            hit = creds_mod.load_portal_session("CST2309001", cache_path=sp, platform="darwin", now_ts=base_t + 600)
            self.assertIsNotNone(hit)
            self.assertTrue(hit["session_valid"])
            self.assertEqual(hit["auth_token"], "tok-abc-123")
            self.assertEqual(hit["semester_id"], "2026/09")
            self.assertEqual(hit["cookies"][0]["name"], "JSESSIONID")

            # After 4h session TTL (<14d): semester_id survives, auth_token expired
            sem_only = creds_mod.load_portal_session("CST2309001", cache_path=sp, platform="darwin", now_ts=base_t + 5 * 3600)
            self.assertIsNotNone(sem_only)
            self.assertFalse(sem_only["session_valid"])
            self.assertEqual(sem_only["semester_id"], "2026/09")
            self.assertNotIn("auth_token", sem_only)

            # After 14d semester TTL: fully expired
            expired = creds_mod.load_portal_session("CST2309001", cache_path=sp, platform="darwin", now_ts=base_t + 15 * 86400)
            self.assertIsNone(expired)

            # Clear specific user only
            creds_mod.save_portal_session("CST2309002", payload, semester_id="2026/09", cache_path=sp, platform="darwin", now_ts=base_t)
            creds_mod.clear_portal_session("CST2309001", cache_path=sp, platform="darwin")
            self.assertIsNone(creds_mod.load_portal_session("CST2309001", cache_path=sp, platform="darwin", now_ts=base_t + 10))
            self.assertIsNotNone(creds_mod.load_portal_session("CST2309002", cache_path=sp, platform="darwin", now_ts=base_t + 10))

        # 2. serialize_portal_session + restore_portal_session cookie round-trip
        tr0 = client_mod.HttpTransport(timeout=2.0)
        tr0.import_cookies([{"name": "SESSION", "value": "s-42", "domain": "acad.xmu.edu.my", "path": "/"}])
        sess0 = {"auth_token": "bearer-xyz", "transport": tr0, "extra_headers": {"X-Test": "ok"}}
        ser = client_mod.serialize_portal_session(sess0, semester_id="2026/09")
        self.assertIsNotNone(ser)
        restored = client_mod.restore_portal_session(ser, prewarm=False)
        self.assertIsNotNone(restored)
        self.assertEqual(restored["auth_token"], "bearer-xyz")
        self.assertEqual(restored["transport"].get_cookie("SESSION"), "s-42")
        client_mod.close_session(sess0)
        client_mod.close_session(restored)

        # 3. HttpTransport.prewarm() opens once, sets TCP_NODELAY, and subsequent request() reuses exact socket
        created_conns = []
        nodelay_calls = []

        class _MockSock:
            def setsockopt(self, level, optname, value):
                nodelay_calls.append((level, optname, value))

        class _PrewarmResp:
            status = 200
            will_close = False
            msg = http.client.HTTPMessage()

            def read(self):
                return b'{"fast":true}'

            def getheaders(self):
                return [("Content-Type", "application/json")]

        class _PrewarmConn:
            def __init__(self, host, port, **kw):
                self.host = host
                self.port = port
                self.sock = None
                self.connected = 0
                self.requests = 0
                self.closed = False
                created_conns.append(self)

            def connect(self):
                self.connected += 1
                self.sock = _MockSock()

            def request(self, *a, **kw):
                self.requests += 1

            def getresponse(self):
                return _PrewarmResp()

            def close(self):
                self.closed = True

        tr_pre = client_mod.HttpTransport(timeout=2.0)
        with mock.patch("xmum_attendance.client.http.client.HTTPSConnection", _PrewarmConn):
            self.assertTrue(tr_pre.prewarm("https://acad.xmu.edu.my"))
            self.assertEqual(len(created_conns), 1)
            self.assertEqual(created_conns[0].connected, 1)
            self.assertTrue(any(opt == socket.TCP_NODELAY and val == 1 for _, opt, val in nodelay_calls))
            st_p, _, raw_p = tr_pre.request("https://acad.xmu.edu.my/api/ping")
        self.assertEqual(st_p, 200)
        self.assertEqual(raw_p, b'{"fast":true}')
        self.assertEqual(len(created_conns), 1, "request() must reuse the pre-warmed socket without opening a 2nd connection")
        self.assertEqual(created_conns[0].requests, 1)
        tr_pre.close()
        self.assertTrue(created_conns[0].closed)
        self.assertFalse(tr_pre.prewarm("https://acad.xmu.edu.my"))

        # 4. run_attendance_checkin(verify=False) skips 2nd query/opt on success, verifies on failure, and re-auths on expired session
        today_iso = client_mod.get_kl_now()[0]
        open_row = {
            "settingId": "set-fast-1",
            "courseCode": "SWE301",
            "courseName": "Fast Systems",
            "roomName": "A2-301",
            "roomNumber": "301",
            "arrangeDate": today_iso,
            "startClassTime": "00:00",
            "endClassTime": "23:59",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
        }
        warm_sess = {"auth_token": "warm-tok", "transport": object()}
        prefetched_in = {"status": "status_only", "date_iso": today_iso, "semester_id": "2026/09", "classes": [dict(open_row)], "session": warm_sess}

        fetch_calls = []
        submit_calls = []
        with mock.patch.object(client_mod, "fetch_daily_classes", side_effect=lambda *a, **kw: (fetch_calls.append(1) or [dict(open_row)])), \
             mock.patch.object(client_mod, "submit_attendance", side_effect=lambda *a, **kw: (submit_calls.append(1) or {"meta": {"statusCode": 200}, "data": True})):
            res_fast = client_mod.run_attendance_checkin(
                "CST2309001", "pw", session=warm_sess, semester_id="2026/09", prefetched=prefetched_in, verify=False
            )
        self.assertEqual(res_fast["status"], "signed_in")
        self.assertTrue(res_fast.get("needs_verify"))
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(len(fetch_calls), 0, "verify=False with prefetched must do 1 POST and 0 query/opt calls")
        self.assertEqual(res_fast["classes"][0]["attendanceStatus"], "1")

        # Ambiguous/failed submit with verify=False MUST still verify via fetch_daily_classes
        fetch_calls.clear()
        with mock.patch.object(client_mod, "fetch_daily_classes", side_effect=lambda *a, **kw: (fetch_calls.append(1) or [dict(open_row)])), \
             mock.patch.object(client_mod, "submit_attendance", return_value={"meta": {"statusCode": 500, "message": "Not in class"}, "data": None}):
            res_ambig = client_mod.run_attendance_checkin(
                "CST2309001", "pw", session=warm_sess, semester_id="2026/09", prefetched=prefetched_in, verify=False
            )
        self.assertEqual(res_ambig["status"], "failed")
        self.assertEqual(len(fetch_calls), 1)

        # Expired cached session during prefetched submit transparently re-authenticates once and succeeds
        fresh_sess = {"auth_token": "fresh-tok", "transport": object()}
        submit_attempts = {"n": 0}
        reauth_calls = []

        def flaky_submit(sess, *a, **kw):
            submit_attempts["n"] += 1
            if submit_attempts["n"] == 1:
                raise client_mod.PortalError("Session expired (HTTP 401)")
            self.assertIs(sess, fresh_sess)
            return {"meta": {"statusCode": 200}, "data": True}

        with mock.patch.object(client_mod, "login_cas_http", side_effect=lambda *a, **kw: (reauth_calls.append(1) or fresh_sess)), \
             mock.patch.object(client_mod, "submit_attendance", side_effect=flaky_submit), \
             mock.patch.object(client_mod, "close_session"):
            res_reauth = client_mod.run_attendance_checkin(
                "CST2309001", "pw", session=warm_sess, semester_id="2026/09", prefetched=prefetched_in, verify=False
            )
        self.assertEqual(res_reauth["status"], "signed_in")
        self.assertEqual(len(reauth_calls), 1)
        self.assertEqual(submit_attempts["n"], 2)
        self.assertIs(res_reauth["session"], fresh_sess)

        # 5. ensure_campus_wifi(defer_srun=True) returns immediately on 10.x IP with 0 subprocesses & 0 Srun calls
        run_hits = []
        srun_hits = []
        w_fast = wifi_mod.ensure_campus_wifi(
            lookup_fn=lambda _h: "10.72.99.5",
            run_fn=lambda cmd: (run_hits.append(cmd) or (0, "", "")),
            platform="darwin",
            preferred_ssid="Student",
            wifi_username="CST2309001",
            wifi_password="pw",
            srun_login_fn=lambda *a, **kw: (srun_hits.append(1) or {"ok": True}),
            defer_srun=True,
        )
        self.assertTrue(w_fast["already_on_campus"])
        self.assertTrue(w_fast["on_campus"])
        self.assertTrue(w_fast.get("srun_deferred"))
        self.assertEqual(w_fast.get("ssid"), "Student")
        self.assertEqual(run_hits, [])
        self.assertEqual(srun_hits, [])

        # 6. should_skip_wifi_refresh(optimistic=True, local_ap_only=True) avoids VPS & tries sign-in on unknown/redacted,
        #    while still returning False on different_ap
        ap_sync_args = []
        for status_val, expect_skip in (("unknown", True), ("redacted", True), ("matched", True), ("different_ap", False)):
            ap_sync_args.clear()
            skip_res, _ = wifi_mod.should_skip_wifi_refresh(
                [dict(open_row)],
                sync_enabled=True,
                check_ap_fn=lambda room, sync_enabled=True: (ap_sync_args.append(sync_enabled) or {"status": status_val}),
                lookup_fn=lambda _h: "10.72.99.5",
                platform="win32",
                optimistic=True,
                local_ap_only=True,
            )
            self.assertEqual(skip_res, expect_skip, f"status={status_val}")
            self.assertEqual(ap_sync_args, [False], "local_ap_only=True must force sync_enabled=False")

        # 7. _run_checkin_with_ap_refresh recovers via direct Srun login when srun_deferred hits a captive-portal error
        wifi_calls = []
        checkin_calls = []
        srun_done = {"ok": False}

        def fake_wifi_defer(**kw):
            wifi_calls.append(dict(kw))
            if kw.get("defer_srun"):
                return {"already_on_campus": True, "on_campus": True, "ssid": "Student", "srun_deferred": True}
            srun_done["ok"] = True
            return {"already_on_campus": True, "on_campus": True, "ssid": "Student", "provisioned": True, "srun_authenticated": True}

        def fake_checkin_defer(**kw):
            checkin_calls.append(dict(kw))
            if not srun_done["ok"]:
                raise client_mod.PortalError("Network error: captive portal reset")
            return {"status": "signed_in", "classes": [dict(open_row, attendanceStatus="1")], "results": [open_row], "session": fresh_sess, "semester_id": "2026/09"}

        with mock.patch.object(app_mod, "ensure_campus_wifi", fake_wifi_defer), \
             mock.patch.object(app_mod, "_REAL_ENSURE_CAMPUS_WIFI", fake_wifi_defer), \
             mock.patch("xmum_attendance.wifi.socket.gethostbyname", return_value="10.72.99.5"), \
             mock.patch.object(wifi_mod, "_macos_iface_ip", return_value="10.72.99.5"), \
             mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "unknown"}), \
             mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_defer), \
             mock.patch.object(app_mod, "_read_last_wifi_user", return_value="CST2309001"), \
             mock.patch.object(app_mod, "_record_last_wifi_user"):
            out_srun, w_srun = app_mod._run_checkin_with_ap_refresh(
                "CST2309001", "pw", do_refresh=True, prefetched=prefetched_in
            )
        self.assertEqual(out_srun["status"], "signed_in")
        self.assertTrue(w_srun.get("srun_authenticated"))
        self.assertEqual(len(wifi_calls), 2)
        self.assertEqual(len(checkin_calls), 2, "must fail fast on 1st captive-portal attempt without sleeping 4.5s")
        self.assertTrue(wifi_calls[0].get("defer_srun"))
        self.assertFalse(wifi_calls[1].get("defer_srun"))
        self.assertFalse(wifi_calls[1].get("force_refresh"), "must authenticate Srun without toggling Wi-Fi off/on")

        # 8. srun._default_srun_get uses shared keep-alive HttpTransport
        srun_tr = srun_mod._get_srun_transport(4.0)
        with mock.patch.object(srun_tr, "request", return_value=(200, {}, b'cb({"error":"ok"})')) as m_srun_req:
            body1 = srun_mod._default_srun_get("http://172.20.1.1/cgi-bin/rad_user_info", 4.0)
            body2 = srun_mod._default_srun_get("http://172.20.1.1/cgi-bin/get_challenge", 4.0)
        self.assertIn("ok", body1)
        self.assertIn("ok", body2)
        self.assertIs(srun_mod._get_srun_transport(4.0), srun_tr)
        self.assertEqual(m_srun_req.call_count, 2)

        # 9. macOS Keychain in-process cache avoids duplicate security subprocesses & invalidates on clear
        creds_mod.clear_keychain_mem_cache()
        sec_subproc_calls = []

        def fake_subproc_run(cmd, **kw):
            sec_subproc_calls.append(list(cmd))
            if "find-generic-password" in cmd:
                if "-w" in cmd:
                    return mock.Mock(returncode=0, stdout="secret-pw\n", stderr="")
                return mock.Mock(returncode=0, stdout='    "acct"<blob>="CST2309001"\n', stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch("subprocess.run", side_effect=fake_subproc_run):
            u1, p1 = creds_mod._keychain_load(account="CST2309001")
            u2, p2 = creds_mod._keychain_load(account="CST2309001")
        self.assertEqual((u1, p1), ("CST2309001", "secret-pw"))
        self.assertEqual((u2, p2), ("CST2309001", "secret-pw"))
        self.assertEqual(len(sec_subproc_calls), 1, "2nd Keychain read in same process must hit RAM cache (0 subprocesses)")
        creds_mod.clear_keychain_mem_cache()

        # 10. room_ap get_current_wifi_info short-TTL cache + invalidate_wifi_info_cache()
        room_ap_mod.invalidate_wifi_info_cache()
        probe_hits = []
        with mock.patch("xmum_attendance.room_ap.sys.platform", "darwin"), \
             mock.patch.object(room_ap_mod, "get_macos_corewlan_info", side_effect=lambda: (probe_hits.append(1) or {"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:01", "platform": "darwin"})):
            i1 = room_ap_mod.get_current_wifi_info()
            i2 = room_ap_mod.get_current_wifi_info()
            room_ap_mod.invalidate_wifi_info_cache()
            i3 = room_ap_mod.get_current_wifi_info()
        self.assertEqual(i1["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(i2["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(i3["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(len(probe_hits), 2, "2nd call within TTL must hit cache; invalidate_wifi_info_cache forces fresh read")
        room_ap_mod.invalidate_wifi_info_cache()

        # 11. DesktopController hydrates persisted session, forwards watcher prefetched, and reconciles optimistic false positive
        saved_sessions = {}
        checkin_seen = []
        verify_called = threading.Event()

        def fake_load_sess(u):
            return {
                "session_valid": True,
                "auth_token": "disk-tok-1",
                "cookies": [{"name": "JSESSIONID", "value": "disk-sid", "domain": "acad.xmu.edu.my", "path": "/"}],
                "semester_id": "2026/09",
                "semester_saved_at": time.time(),
            }

        def fake_save_sess(u, ser, semester_id=""):
            saved_sessions[u] = (ser, semester_id)

        def fake_runner_ctrl(u, p, **kw):
            checkin_seen.append(dict(kw))
            return (
                {
                    "status": "signed_in",
                    "needs_verify": True,
                    "date_iso": today_iso,
                    "semester_id": "2026/09",
                    "classes": [dict(open_row, attendanceStatus="1")],
                    "results": [dict(open_row, submitted=True)],
                    "session": kw.get("session") or warm_sess,
                },
                {"on_campus": True, "ssid": "Student-5G"},
            )

        args = argparse.Namespace(reset=False, status=False, code="", no_wifi_switch=False, no_refresh_wifi=False)
        ctrl = bridge_mod.DesktopController(
            args,
            enable_background_threads=False,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            checkin_runner=fake_runner_ctrl,
            load_session_cache_fn=fake_load_sess,
            save_session_cache_fn=fake_save_sess,
            clear_session_cache_fn=lambda u=None: saved_sessions.clear(),
            check_ap_fn=lambda room, sync_enabled=True: {"status": "matched"},
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": True},
            save_prefs_fn=lambda d: None,
            notify_fn=lambda t, b: True,
        )
        ctrl.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and ctrl.get_state()["view"].get("screen") != "today":
            time.sleep(0.02)

        self.assertTrue(checkin_seen)
        self.assertIsNotNone(checkin_seen[0].get("session"), "start() must hydrate persisted session before checkin")
        self.assertEqual(checkin_seen[0]["session"].get("auth_token"), "disk-tok-1")
        self.assertEqual(checkin_seen[0].get("semester_id"), "2026/09")
        self.assertTrue(checkin_seen[0].get("fast_verify"))
        self.assertEqual(ctrl.get_state()["view"].get("kind"), "signed_in")

        # Simulate background verification discovering server did NOT record sign-in (reconciliation)
        ctrl._enable_bg = True
        with mock.patch.object(bridge_mod, "fetch_daily_classes", side_effect=lambda *a, **kw: (verify_called.set() or [dict(open_row, attendanceStatus="0")])):
            ctrl._verify_signed_in_bg(
                "CST2309001",
                today_iso,
                ctrl._session,
                "2026/09",
                [dict(open_row, submitted=True)],
                ctrl._active_req_id,
            )
            self.assertTrue(verify_called.wait(timeout=2.0), "_verify_signed_in_bg should run when enabled")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and ctrl.get_state()["view"].get("kind") == "signed_in":
                time.sleep(0.02)
        ctrl._enable_bg = False

        reconciled_view = ctrl.get_state()["view"]
        self.assertEqual(reconciled_view.get("screen"), "today")
        self.assertEqual(reconciled_view.get("kind"), "none_open", "reconciliation must downgrade unverified optimistic sign-in")

        # Targeted click reuses fresh (<5 min) live _schedule_cache as prefetched
        checkin_seen.clear()
        ctrl.start_checkin(target_setting_id="set-fast-1")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not checkin_seen:
            time.sleep(0.02)
        self.assertEqual(len(checkin_seen), 1)
        self.assertIsInstance(checkin_seen[0].get("prefetched"), dict)
        self.assertEqual(checkin_seen[0]["prefetched"]["classes"][0]["settingId"], "set-fast-1")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and ctrl._checkin_in_flight:
            time.sleep(0.02)

        # Watcher handoff forwards warm session + all_classes as prefetched on auto check-in
        checkin_seen.clear()
        ctrl._watcher = mock.Mock(_session=fresh_sess, _semester_id="2026/09")
        ctrl._auto_checked_ids.clear()
        action_res = ctrl._handle_watcher_open([dict(open_row)], [dict(open_row)])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not checkin_seen:
            time.sleep(0.02)
        self.assertEqual(action_res, "auto_checkin")
        self.assertEqual(len(checkin_seen), 1)
        self.assertIsInstance(checkin_seen[0].get("prefetched"), dict)
        self.assertEqual(checkin_seen[0]["prefetched"]["classes"][0]["settingId"], "set-fast-1")
        ctrl.shutdown()

    def test_mobile_fast_signin_optimizations(self):
        import http.client
        import importlib.util
        import socket

        repo_root = Path(__file__).resolve().parent.parent

        # 1. Android Termux script: session cache TTL, KeepAliveTransport prewarm/cookie reuse, valid self-update payload
        termux_path = repo_root / "mobile" / "android" / "android_checkin.py"
        tspec = importlib.util.spec_from_file_location("android_checkin_fast_test", termux_path)
        tmod = importlib.util.module_from_spec(tspec)
        tspec.loader.exec_module(tmod)

        self.assertTrue(tmod.is_valid_android_script_payload(termux_path.read_text(encoding="utf-8")))

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "termux_session.json"
            base_t = 1_770_000_000.0
            tmod.save_session_cache(
                "cst2309001",
                auth_token="termux-tok-1",
                cookies=[{"name": "JSESSIONID", "value": "tsid-1", "domain": "acad.xmu.edu.my", "path": "/"}],
                extra_headers={"loginuserid": "u99"},
                semester_id="2026/09",
                cache_path=sp,
                now_ts=base_t,
            )
            hit = tmod.load_session_cache("CST2309001", cache_path=sp, now_ts=base_t + 300)
            self.assertIsNotNone(hit)
            self.assertTrue(hit["session_valid"])
            self.assertEqual(hit["auth_token"], "termux-tok-1")
            self.assertEqual(hit["semester_id"], "2026/09")

            sem_only = tmod.load_session_cache("CST2309001", cache_path=sp, now_ts=base_t + 5 * 3600)
            self.assertIsNotNone(sem_only)
            self.assertFalse(sem_only["session_valid"])
            self.assertEqual(sem_only["semester_id"], "2026/09")

            self.assertIsNone(tmod.load_session_cache("CST2309001", cache_path=sp, now_ts=base_t + 15 * 86400))
            tmod.clear_session_cache("CST2309001", cache_path=sp)
            self.assertIsNone(tmod.load_session_cache("CST2309001", cache_path=sp, now_ts=base_t + 10))

        t_conns = []
        t_nodelay = []

        class _TSock:
            def setsockopt(self, level, opt, val):
                t_nodelay.append((level, opt, val))

        class _TResp:
            status = 200
            will_close = False
            msg = http.client.HTTPMessage()

            def read(self):
                return b'{"ok":true}'

            def getheaders(self):
                return [("Content-Type", "application/json")]

        class _TConn:
            def __init__(self, host, port, **kw):
                self.sock = None
                self.reqs = 0
                t_conns.append(self)

            def connect(self):
                self.sock = _TSock()

            def request(self, *a, **kw):
                self.reqs += 1

            def getresponse(self):
                return _TResp()

            def close(self):
                pass

        tr = tmod._KeepAliveTransport(timeout=2.0)
        tr.import_cookies([{"name": "JSESSIONID", "value": "k-1", "domain": "acad.xmu.edu.my", "path": "/"}])
        self.assertEqual(tr.export_cookies()[0]["value"], "k-1")
        with mock.patch.object(tmod.http.client, "HTTPSConnection", _TConn):
            self.assertTrue(tr.prewarm("https://acad.xmu.edu.my"))
            st_t, _, body_t = tr.request("https://acad.xmu.edu.my/ping")
        self.assertEqual(st_t, 200)
        self.assertEqual(body_t, b'{"ok":true}')
        self.assertEqual(len(t_conns), 1)
        self.assertEqual(t_conns[0].reqs, 1)
        self.assertTrue(any(opt == socket.TCP_NODELAY and val == 1 for _, opt, val in t_nodelay))
        tr.close()

        # 2. iOS Scriptable: Keychain session cache TTL, fast-verify skips 2nd fetchClasses, expired-session transparent re-auth
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_fast = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
(async () => {{
  const kv = new Map();
  const fakeKc = {{
    contains: (k) => kv.has(k),
    get: (k) => kv.get(k),
    set: (k, v) => kv.set(k, String(v)),
    remove: (k) => kv.delete(k),
  }};
  const acctStore = mod.createKeychainAccountStore(fakeKc);
  const sessStore = mod.createSessionCacheStore(fakeKc);
  acctStore.saveAccount("CST2309001", "pw1");

  const baseMs = 1770000000000;
  const ck = new Map([["JSESSIONID", "ios-sid-1"]]);
  sessStore.save("CST2309001", {{ authToken: "ios-tok-1", cookieMap: ck, extraHeaders: {{ loginuserid: "u7" }} }}, "2026/09", baseMs);

  const hit = sessStore.load("CST2309001", baseMs + 600000);
  assert.ok(hit && hit.session && hit.session.authToken === "ios-tok-1");
  assert.strictEqual(hit.session.cookieMap.get("JSESSIONID"), "ios-sid-1");
  assert.strictEqual(hit.semesterId, "2026/09");

  const semOnly = sessStore.load("CST2309001", baseMs + 5 * 3600000);
  assert.ok(semOnly && semOnly.session === null && semOnly.semesterId === "2026/09");

  const expired = sessStore.load("CST2309001", baseMs + 15 * 86400000);
  assert.strictEqual(expired, null);

  // Saving updated password invalidates cached session
  acctStore.saveAccount("CST2309001", "pw2");
  assert.strictEqual(sessStore.load("CST2309001", baseMs + 1000), null);

  // executeAttendanceFlow with warm session: 0 loginCas, 0 fetchSemester, 1 fetchClasses (fast-verify skips 2nd!)
  const openCls = {{
    courseCode: "SWE301",
    courseName: "Fast Systems",
    roomName: "A2#G11",
    roomNumber: "211",
    startClassTime: "10:00",
    endClassTime: "12:00",
    settingId: "s_fast_1",
    attendanceStatus: "0",
  }};
  let logins = 0, sems = 0, fetches = 0, submits = 0, posts = 0;
  const cachedSess = {{ authToken: "warm-tok", cookieMap: new Map(), extraHeaders: {{}} }};
  const rFast = await mod.executeAttendanceFlow(
    mod.parseShortcutParam({{ mode: "checkin", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }}),
    {{
      creds: {{ username: "CST2309001", password: "pw2" }},
      interactive: false,
      loadSession: () => ({{ session: cachedSess, semesterId: "2026/09" }}),
      saveSession: () => {{}},
      loginCas: async () => {{ logins++; return {{ authToken: "new-tok", cookieMap: new Map(), extraHeaders: {{}} }}; }},
      fetchSemester: async () => {{ sems++; return "2026/09"; }},
      fetchClasses: async () => {{ fetches++; return [openCls]; }},
      submitAttendance: async () => {{ submits++; return {{ meta: {{ success: true, statusCode: 200 }}, data: true }}; }},
      notify: async () => {{}},
      setShortcutOutput: () => {{}},
      loadCache: () => ({{}}),
      saveCache: () => {{}},
      fetchRoomAps: async () => [],
      postRoomAp: async () => {{ posts++; return {{ ok: true }}; }},
      nowDate: () => new Date("2026-12-03T02:15:00Z"),
      sleepFn: async () => {{}},
    }}
  );
  assert.strictEqual(rFast.outcome, "signed_in");
  assert.strictEqual(logins, 0);
  assert.strictEqual(sems, 0);
  assert.strictEqual(fetches, 1, "fastVerify must skip 2nd fetchClasses on clean submit success");
  assert.strictEqual(submits, 1);
  assert.strictEqual(posts, 1);
  assert.strictEqual(rFast.classes[0].attendanceStatus, "1");

  // Expired cached session during submit transparently re-auths once and succeeds
  logins = 0; submits = 0;
  let savedNew = null;
  const rReauth = await mod.executeAttendanceFlow(
    mod.parseShortcutParam({{ mode: "checkin", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }}),
    {{
      creds: {{ username: "CST2309001", password: "pw2" }},
      interactive: false,
      loadSession: () => ({{ session: cachedSess, semesterId: "2026/09" }}),
      saveSession: (_u, s, sem) => {{ savedNew = {{ s, sem }}; }},
      loginCas: async () => {{ logins++; return {{ authToken: "reauth-tok", cookieMap: new Map(), extraHeaders: {{}} }}; }},
      fetchSemester: async () => "2026/09",
      fetchClasses: async () => [openCls],
      submitAttendance: async (s) => {{
        submits++;
        if (s.authToken === "warm-tok") {{
          const e = new Error("Academic session expired (HTTP 401)");
          e.code = "ACAD_SESSION_EXPIRED";
          throw e;
        }}
        return {{ meta: {{ success: true }}, data: true }};
      }},
      notify: async () => {{}},
      setShortcutOutput: () => {{}},
      loadCache: () => ({{}}),
      saveCache: () => {{}},
      fetchRoomAps: async () => [],
      postRoomAp: async () => ({{ ok: true }}),
      nowDate: () => new Date("2026-12-03T02:15:00Z"),
      sleepFn: async () => {{}},
    }}
  );
  assert.strictEqual(rReauth.outcome, "signed_in");
  assert.strictEqual(logins, 1);
  assert.strictEqual(submits, 2);
  assert.ok(savedNew && savedNew.s.authToken === "reauth-tok");
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            proc_m = subprocess.run(["node", "-e", node_fast], capture_output=True, text=True, check=False)
            self.assertEqual(proc_m.returncode, 0, f"iOS fast-signin node test failed:\n{proc_m.stderr}\n{proc_m.stdout}")

    def test_round2_seven_speed_optimizations(self):
        import datetime as _dt
        import importlib.util
        import zipfile
        from xmum_attendance import client as client_mod
        from xmum_attendance import credentials as cred_mod
        from xmum_attendance import notifier as notif_mod
        from xmum_attendance import updater as upd_mod

        repo_root = Path(__file__).resolve().parent.parent

        # 1. Windows --onedir fast bundle detection, check_for_update, ZipSlip guard, staging & commit
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_onedir = tmp_path / "Downloads" / "XMUM-Attendance-Windows"
            (dl_onedir / "_internal").mkdir(parents=True)
            exe_onedir = dl_onedir / "XMUM-Attendance-Windows.exe"
            exe_onedir.write_bytes(b"MZ" + b"\x00" * 60_000)

            info_od = upd_mod.detect_install_mode(executable=str(exe_onedir), platform="win32", frozen=True)
            self.assertEqual(info_od["mode"], "windows_onedir")
            self.assertEqual(info_od["app_dir"], dl_onedir.resolve())
            self.assertTrue(upd_mod.can_auto_update(info_od))

            prompt_od = upd_mod.detect_install_location_prompt(
                info_od,
                home_dir=tmp_path,
                local_appdata=str(tmp_path / "AppData" / "Local"),
            )
            self.assertIsNotNone(prompt_od)
            self.assertEqual(prompt_od["kind"], "windows_install_local")
            self.assertEqual(prompt_od["sourcePath"], str(dl_onedir.resolve()))

            # Onefile install (no _internal dir) remains windows_exe
            onefile_exe = tmp_path / "Downloads" / "XMUM-Attendance-Windows.exe"
            onefile_exe.write_bytes(b"MZ" + b"\x00" * 1024)
            info_of = upd_mod.detect_install_mode(executable=str(onefile_exe), platform="win32", frozen=True)
            self.assertEqual(info_of["mode"], "windows_exe")

            # check_for_update returns both asset_url (.exe) and onedir_asset_url (.zip)
            fake_sha = "a" * 64
            rel_payload = {
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/tag/v9.9.9",
                "assets": [
                    {
                        "name": "XMUM-Attendance-Windows.exe",
                        "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v9.9.9/XMUM-Attendance-Windows.exe",
                        "size": 15000000,
                    },
                    {
                        "name": "XMUM-Attendance-Windows.zip",
                        "browser_download_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v9.9.9/XMUM-Attendance-Windows.zip",
                        "digest": f"sha256:{fake_sha}",
                        "size": 16000000,
                    },
                ],
            }
            upd_meta = upd_mod.check_for_update(
                current_version="1.0.0",
                platform="win32",
                fetch_fn=lambda _u, _h, _t: (200, json.dumps(rel_payload).encode()),
            )
            self.assertIsNotNone(upd_meta)
            self.assertTrue(upd_meta["asset_url"].endswith("XMUM-Attendance-Windows.exe"))
            self.assertTrue(upd_meta["onedir_asset_url"].endswith("XMUM-Attendance-Windows.zip"))
            self.assertEqual(upd_meta["onedir_asset_sha256"], fake_sha)

            # ZipSlip path traversal must be blocked
            bad_zip = tmp_path / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.exe", b"MZevil")
            with self.assertRaises(RuntimeError):
                upd_mod._safe_extract_windows_onedir_zip(bad_zip, tmp_path / "ext_bad")

            # Valid --onedir zip stages and generates atomic swap batch script
            good_zip = tmp_path / "good.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr("XMUM-Attendance-Windows/XMUM-Attendance-Windows.exe", b"MZ" + b"\x00" * 60_000)
                zf.writestr("XMUM-Attendance-Windows/_internal/python311.dll", b"dll")

            def fake_dl(_url, dest, **_kw):
                shutil.copy2(good_zip, dest)

            with mock.patch.object(upd_mod, "_download_file", side_effect=fake_dl):
                staged = upd_mod.stage_update(upd_meta, install_info=info_od)
            self.assertEqual(staged["status"], "staged")
            self.assertEqual(staged["mode"], "windows_onedir")
            self.assertTrue((Path(staged["staged_dir"]) / "_internal" / "python311.dll").is_file())

            with mock.patch.object(upd_mod.subprocess, "Popen") as mock_popen:
                res_commit = upd_mod.commit_staged_update(staged, relaunch=True, pid=4242)
            self.assertEqual(res_commit["status"], "restarting")
            mock_popen.assert_called_once()
            bat_file = dl_onedir.parent / "_xmum_update.bat"
            self.assertTrue(bat_file.is_file())
            bat_text = bat_file.read_text(encoding="utf-8")
            self.assertIn("PYINSTALLER_RESET_ENVIRONMENT=1", bat_text)
            self.assertIn('start "" "!EXE!"', bat_text)
            upd_mod.cleanup_staged_update(staged)
            self.assertFalse(Path(staged["tmp_dir"]).exists())

        # 3. Singleton SSLContext & early prewarm transport handoff
        self.assertIs(client_mod.build_ssl_context(), client_mod.build_ssl_context())
        fake_t = client_mod.HttpTransport(timeout=5.0)
        with client_mod._EARLY_PREWARM_LOCK:
            client_mod._EARLY_PREWARM_TRANSPORT = fake_t
            client_mod._EARLY_PREWARM_TS = time.monotonic()
        adopted = client_mod.take_early_prewarm_transport()
        self.assertIs(adopted, fake_t)
        self.assertIsNone(client_mod.take_early_prewarm_transport())
        fake_t.close()

        # 4. Native macOS Keychain helper returns cleanly without hanging/prompting for missing test key
        if sys.platform == "darwin":
            val = cred_mod._keychain_native_load("com.xmum.attendance.nonexistent.test.svc", "NOUSER")
            self.assertIsNone(val)

        # 5. Android headless widget & XmumApplication registration checks
        manifest_text = (repo_root / "mobile" / "android" / "xmum-app" / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
        self.assertIn('android:name=".XmumApplication"', manifest_text)
        self.assertIn("android.permission.POST_NOTIFICATIONS", manifest_text)
        widget_text = (
            repo_root / "mobile" / "android" / "xmum-app" / "app" / "src" / "main" / "java" / "com" / "xmum" / "attendance" / "AttendanceWidgetProvider.kt"
        ).read_text(encoding="utf-8")
        self.assertIn("ACTION_WIDGET_CHECKIN", widget_text)
        self.assertIn("goAsync()", widget_text)
        self.assertIn("PendingIntent.getBroadcast", widget_text)

        # 6. Pre-class watcher: 2s opening burst window + proactive >3.5h refresh + isolated seeded transport
        sched = [{"startClassTime": "09:00", "endClassTime": "11:00", "arrangeDate": "2026-12-22", "attendanceStatus": ""}]
        self.assertEqual(notif_mod.compute_next_poll_delay(sched, "08:50", today_iso="2026-12-22")[0], 8.0)
        self.assertEqual(notif_mod.compute_next_poll_delay(sched, "08:59", today_iso="2026-12-22")[0], 2.0)
        self.assertEqual(notif_mod.compute_next_poll_delay(sched, "09:02", today_iso="2026-12-22")[0], 2.0)
        self.assertEqual(notif_mod.compute_next_poll_delay(sched, "09:03", today_iso="2026-12-22")[0], 8.0)

        caller_transport = client_mod.HttpTransport(timeout=5.0)
        caller_closed = []
        orig_caller_close = caller_transport.close
        caller_transport.close = lambda: (caller_closed.append(1), orig_caller_close())
        caller_session = {
            "transport": caller_transport,
            "auth_token": "old-tok",
            "extra_headers": {"loginuserid": "u1"},
        }
        prewarm_calls = []
        login_calls = []

        def fake_login(_u, _p):
            login_calls.append(1)
            t2 = client_mod.HttpTransport(timeout=5.0)
            t2.prewarm_async = lambda url: prewarm_calls.append(url)
            return {"transport": t2, "auth_token": "fresh-tok", "extra_headers": {}}

        watcher = notif_mod.AttendanceWatcher(
            username="CST2309001",
            password="pw",
            initial_session=caller_session,
            initial_semester_id="2026/09",
            login_fn=fake_login,
            session_refresh_age_sec=100.0,
        )
        # Seeded session is cloned onto its own transport
        self.assertIsNot(watcher._session["transport"], caller_transport)
        # Simulate >3.5h old session: prepare_for_class_window proactively refreshes + prewarms
        watcher._session_created_at = time.time() - 500.0
        watcher.prepare_for_class_window()
        self.assertEqual(len(login_calls), 1)
        self.assertEqual(watcher._session["auth_token"], "fresh-tok")
        self.assertTrue(any("acad.xmu.edu.my" in u for u in prewarm_calls))
        watcher.stop()
        # Stopping watcher never touched caller's transport
        self.assertEqual(caller_closed, [])
        orig_caller_close()

        # 7. 3-min open settingId disk cache (Desktop + Speculative 1-POST & Fallback + Termux + iOS)
        open_cls = {
            "arrangeDate": "2026-12-22",
            "courseCode": "SWE301",
            "courseName": "Fast Systems",
            "roomName": "A2#G11",
            "roomNumber": "211",
            "startClassTime": "10:00",
            "endClassTime": "12:00",
            "settingId": "s_spec_1",
            "attendanceStatus": "0",
        }
        with tempfile.TemporaryDirectory() as tmp:
            sc_path = Path(tmp) / "sess.json"
            s_obj = {"transport": client_mod.HttpTransport(timeout=5.0), "auth_token": "tok-oc", "extra_headers": {}}
            t0 = 1_770_000_000.0
            self.assertTrue(
                cred_mod.save_portal_session(
                    "CST2309001",
                    s_obj,
                    semester_id="2026/09",
                    open_class=open_cls,
                    cache_path=sc_path,
                    platform="linux",
                    now_ts=t0,
                )
            )
            hit = cred_mod.load_portal_session(
                "CST2309001", cache_path=sc_path, platform="linux", now_ts=t0 + 60.0, today_iso="2026-12-22"
            )
            self.assertIsNotNone(hit)
            self.assertEqual(hit["open_class"]["settingId"], "s_spec_1")
            # Wrong date drops open_class but preserves session
            wrong_day = cred_mod.load_portal_session(
                "CST2309001", cache_path=sc_path, platform="linux", now_ts=t0 + 60.0, today_iso="2026-12-23"
            )
            self.assertIsNone(wrong_day.get("open_class"))
            self.assertEqual(wrong_day.get("auth_token"), "tok-oc")
            # >180s TTL expires open_class but preserves session
            expired_oc = cred_mod.load_portal_session(
                "CST2309001", cache_path=sc_path, platform="linux", now_ts=t0 + 200.0, today_iso="2026-12-22"
            )
            self.assertIsNone(expired_oc.get("open_class"))
            self.assertEqual(expired_oc.get("auth_token"), "tok-oc")
            # clear_open_class wipes open_class immediately
            cred_mod.save_portal_session(
                "CST2309001",
                s_obj,
                semester_id="2026/09",
                clear_open_class=True,
                cache_path=sc_path,
                platform="linux",
                now_ts=t0 + 10.0,
            )
            cleared = cred_mod.load_portal_session(
                "CST2309001", cache_path=sc_path, platform="linux", now_ts=t0 + 20.0, today_iso="2026-12-22"
            )
            self.assertIsNone(cleared.get("open_class"))
            client_mod.close_session(s_obj)

        # Speculative 1-POST hit (0 query/opt!) and automatic fallback on stale settingId rejection
        kl_now = _dt.datetime(2026, 12, 22, 10, 15, tzinfo=_dt.timezone(_dt.timedelta(hours=8)))
        calls_hit = []
        sess_spec = {"transport": client_mod.HttpTransport(timeout=5.0), "auth_token": "tok-s", "extra_headers": {}}
        with mock.patch.object(
            client_mod,
            "acad_request",
            side_effect=lambda _s, path, method="POST", body=None: (
                calls_hit.append((path, body)) or {"meta": {"success": True, "statusCode": 200}, "data": True}
            ),
        ):
            res_hit = client_mod.run_attendance_checkin(
                "CST2309001",
                "pw",
                date_iso="2026-12-22",
                session=sess_spec,
                semester_id="2026/09",
                prefetched={"date": "2026-12-22", "classes": [open_cls], "speculative": True},
                verify=False,
                now=kl_now,
            )
        self.assertEqual(res_hit["status"], "signed_in")
        self.assertEqual([p for p, _ in calls_hit], ["/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendance"])

        calls_fb = []
        fresh_cls = dict(open_cls, settingId="s_live_2")

        def fake_acad_fb(_s, path, method="POST", body=None):
            calls_fb.append((path, (body or {}).get("settingId")))
            if path.endswith("query/opt"):
                return {"meta": {"success": True, "statusCode": 200}, "data": {"records": [fresh_cls]}}
            if (body or {}).get("settingId") == "s_spec_1":
                return {"meta": {"success": False, "message": "Attendance slot closed"}, "data": False}
            return {"meta": {"success": True, "statusCode": 200}, "data": True}

        with mock.patch.object(client_mod, "acad_request", side_effect=fake_acad_fb):
            res_fb = client_mod.run_attendance_checkin(
                "CST2309001",
                "pw",
                date_iso="2026-12-22",
                session=sess_spec,
                semester_id="2026/09",
                prefetched={"date": "2026-12-22", "classes": [open_cls], "speculative": True},
                verify=False,
                now=kl_now,
            )
        self.assertEqual(res_fb["status"], "signed_in")
        self.assertEqual(res_fb["results"][0]["settingId"], "s_live_2")
        self.assertEqual(
            [p.rsplit("/", 1)[-1] for p, _ in calls_fb],
            ["updateStuAttendance", "opt", "updateStuAttendance"],
        )
        client_mod.close_session(sess_spec)

        # Termux open_class 3-min cache & singleton SSLContext
        t_spec = importlib.util.spec_from_file_location("xmum_termux_r2", repo_root / "mobile" / "android" / "android_checkin.py")
        t_mod = importlib.util.module_from_spec(t_spec)
        t_spec.loader.exec_module(t_mod)
        self.assertIs(t_mod._get_ssl_ctx(), t_mod._get_ssl_ctx())
        with tempfile.TemporaryDirectory() as tmp:
            tc_path = Path(tmp) / "termux_sess.json"
            t0 = 1_770_000_000.0
            t_mod.save_session_cache(
                "CST2309001",
                auth_token="t-tok",
                semester_id="2026/09",
                open_class=open_cls,
                cache_path=tc_path,
                now_ts=t0,
            )
            thit = t_mod.load_session_cache("CST2309001", cache_path=tc_path, now_ts=t0 + 45.0, today_iso="2026-12-22")
            self.assertIsNotNone(thit)
            self.assertEqual(thit["open_class"]["settingId"], "s_spec_1")
            texp = t_mod.load_session_cache("CST2309001", cache_path=tc_path, now_ts=t0 + 200.0, today_iso="2026-12-22")
            self.assertIsNone(texp.get("open_class"))
            self.assertTrue(texp.get("session_valid"))
            self.assertEqual(texp.get("auth_token"), "t-tok")

        # iOS Scriptable 3-min openClass cache + speculative 1-POST + fallback
        if shutil.which("node"):
            ios_script = repo_root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_r2 = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
(async () => {{
  const kv = new Map();
  const fakeKc = {{
    contains: (k) => kv.has(k),
    get: (k) => kv.get(k),
    set: (k, v) => kv.set(k, String(v)),
    remove: (k) => kv.delete(k),
  }};
  const store = mod.createSessionCacheStore(fakeKc);
  const baseMs = 1770000000000;
  const openCls = {{
    arrangeDate: "2026-12-03",
    courseCode: "SWE301",
    courseName: "Fast Systems",
    roomName: "A2#G11",
    roomNumber: "211",
    startClassTime: "10:00",
    endClassTime: "12:00",
    settingId: "s_ios_spec_1",
    attendanceStatus: "0",
  }};
  const sess = {{ authToken: "ios-tok-r2", cookieMap: new Map([["JSESSIONID", "sid1"]]), extraHeaders: {{}} }};
  store.save("CST2309001", sess, "2026/09", baseMs, {{ openClass: openCls }});

  const hit = store.load("CST2309001", baseMs + 60000, "2026-12-03");
  assert.ok(hit && hit.openClass && hit.openClass.settingId === "s_ios_spec_1");
  const wrongDay = store.load("CST2309001", baseMs + 60000, "2026-12-04");
  assert.strictEqual(wrongDay.openClass, null);
  const expired = store.load("CST2309001", baseMs + 200000, "2026-12-03");
  assert.strictEqual(expired.openClass, null);
  assert.ok(expired.session);

  // Speculative 1-POST hit: 0 fetchClasses, 1 submitAttendance
  let fetches = 0, submits = 0;
  const r1 = await mod.executeAttendanceFlow(
    mod.parseShortcutParam({{ mode: "checkin", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }}),
    {{
      creds: {{ username: "CST2309001", password: "pw" }},
      interactive: false,
      loadSession: () => ({{ session: sess, semesterId: "2026/09", openClass: openCls }}),
      saveSession: () => {{}},
      loginCas: async () => sess,
      fetchSemester: async () => "2026/09",
      fetchClasses: async () => {{ fetches++; return [openCls]; }},
      submitAttendance: async () => {{ submits++; return {{ meta: {{ success: true, statusCode: 200 }}, data: true }}; }},
      notify: async () => {{}},
      setShortcutOutput: () => {{}},
      loadCache: () => ({{}}),
      saveCache: () => {{}},
      fetchRoomAps: async () => [],
      postRoomAp: async () => ({{ ok: true }}),
      nowDate: () => new Date("2026-12-03T02:15:00Z"),
      sleepFn: async () => {{}},
    }}
  );
  assert.strictEqual(r1.outcome, "signed_in");
  assert.strictEqual(fetches, 0, "speculative 1-POST hit must skip fetchClasses");
  assert.strictEqual(submits, 1);

  // Speculative rejection falls back seamlessly to live fetchClasses + submit
  fetches = 0; submits = 0;
  const freshCls = {{ ...openCls, settingId: "s_ios_live_2" }};
  const r2 = await mod.executeAttendanceFlow(
    mod.parseShortcutParam({{ mode: "checkin", ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:11", rssi: -55 }}),
    {{
      creds: {{ username: "CST2309001", password: "pw" }},
      interactive: false,
      loadSession: () => ({{ session: sess, semesterId: "2026/09", openClass: openCls }}),
      saveSession: () => {{}},
      loginCas: async () => sess,
      fetchSemester: async () => "2026/09",
      fetchClasses: async () => {{ fetches++; return [freshCls]; }},
      submitAttendance: async (_s, body) => {{
        submits++;
        if (body.settingId === "s_ios_spec_1") return {{ meta: {{ success: false, message: "Closed" }}, data: false }};
        return {{ meta: {{ success: true, statusCode: 200 }}, data: true }};
      }},
      notify: async () => {{}},
      setShortcutOutput: () => {{}},
      loadCache: () => ({{}}),
      saveCache: () => {{}},
      fetchRoomAps: async () => [],
      postRoomAp: async () => ({{ ok: true }}),
      nowDate: () => new Date("2026-12-03T02:15:00Z"),
      sleepFn: async () => {{}},
    }}
  );
  assert.strictEqual(r2.outcome, "signed_in");
  assert.strictEqual(fetches, 1);
  assert.strictEqual(submits, 2);
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            proc_r2 = subprocess.run(["node", "-e", node_r2], capture_output=True, text=True, check=False)
            self.assertEqual(proc_r2.returncode, 0, f"iOS round-2 node test failed:\n{proc_r2.stderr}\n{proc_r2.stdout}")

    def test_macos_file_secret_store_zero_keychain_prompts(self):
        import ctypes
        import xmum_attendance.credentials as creds_mod

        # 1. ACL-blocked legacy Keychain never invokes interactive `security -w`, marks migrated=True once, and never retries
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "secrets.json"
            idx_path = Path(tmp) / "accounts.json"
            idx_path.write_text(json.dumps({"active": "DSC2502221", "accounts": ["DSC2502221"]}), encoding="utf-8")
            sec_cli_calls = []
            native_list_calls = []
            native_load_calls = []

            creds_mod.clear_keychain_mem_cache()
            try:
                with mock.patch.object(creds_mod.sys, "platform", "darwin"), \
                     mock.patch.dict(os.environ, {"XMUM_FILE_SECRETS": "1", "XMUM_SECRET_STORE_PATH": str(store_path)}), \
                     mock.patch.object(creds_mod, "_default_security_run", side_effect=lambda *a, **k: (sec_cli_calls.append(a), (1, "", ""))[1]), \
                     mock.patch.object(creds_mod, "_keychain_native_list_accounts", side_effect=lambda svc: (native_list_calls.append(svc), ["DSC2502221"])[1]), \
                     mock.patch.object(creds_mod, "_keychain_native_load", side_effect=lambda svc, acct: (native_load_calls.append((svc, acct)), None)[1]):
                    u, p = creds_mod.load_credentials(env={}, platform="darwin", accounts_path=idx_path, use_keychain=True)
                    self.assertEqual((u, p), ("", ""))
                    self.assertEqual(creds_mod.list_saved_accounts(platform="darwin", accounts_path=idx_path, use_keychain=True), [])
                    # Simulate a new app version launch (clear RAM cache): must NOT touch Keychain again
                    creds_mod.clear_keychain_mem_cache()
                    self.assertEqual(creds_mod.load_credentials(env={}, platform="darwin", accounts_path=idx_path, use_keychain=True), ("", ""))
                    self.assertEqual(creds_mod.list_saved_accounts(platform="darwin", accounts_path=idx_path, use_keychain=True), [])

                self.assertEqual(sec_cli_calls, [], "file secret store must never call interactive security CLI")
                self.assertEqual(len(native_list_calls), 1, "legacy Keychain discovery must run at most once")
                self.assertEqual(len(native_load_calls), 1, "legacy Keychain silent read must run at most once")
                on_disk = json.loads(store_path.read_text(encoding="utf-8"))
                self.assertTrue(on_disk["migrated"])
            finally:
                creds_mod.clear_keychain_mem_cache()

        # 2. Silent multi-account migration migrates all readable accounts in one pass and persists across restarts
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "secrets.json"
            idx_path = Path(tmp) / "accounts.json"
            idx_path.write_text(json.dumps({"active": "CST2309001", "accounts": ["CST2309001", "DSC2502221"]}), encoding="utf-8")
            legacy_items = {"cst2309001": "PassOne#1", "DSC2502221": "PassTwo#2"}
            native_calls = []

            creds_mod.clear_keychain_mem_cache()
            try:
                with mock.patch.object(creds_mod.sys, "platform", "darwin"), \
                     mock.patch.dict(os.environ, {"XMUM_FILE_SECRETS": "1", "XMUM_SECRET_STORE_PATH": str(store_path)}), \
                     mock.patch.object(creds_mod, "_default_security_run", side_effect=AssertionError("security CLI must not be called")), \
                     mock.patch.object(creds_mod, "_keychain_native_list_accounts", return_value=list(legacy_items.keys())), \
                     mock.patch.object(creds_mod, "_keychain_native_load", side_effect=lambda svc, acct: (native_calls.append(acct), legacy_items.get(acct))[1]):
                    self.assertEqual(
                        creds_mod.load_credentials(env={}, platform="darwin", accounts_path=idx_path, use_keychain=True),
                        ("CST2309001", "PassOne#1"),
                    )
                    self.assertEqual(
                        creds_mod.list_saved_accounts(platform="darwin", accounts_path=idx_path, use_keychain=True),
                        ["CST2309001", "DSC2502221"],
                    )
                    # Simulate app update / restart: Keychain must not be touched at all
                    creds_mod.clear_keychain_mem_cache()
                    self.assertEqual(
                        creds_mod.switch_saved_account("DSC2502221", platform="darwin", accounts_path=idx_path, use_keychain=True),
                        ("DSC2502221", "PassTwo#2"),
                    )
                    self.assertEqual(
                        creds_mod.load_credentials(env={}, platform="darwin", accounts_path=idx_path, use_keychain=True),
                        ("DSC2502221", "PassTwo#2"),
                    )
                self.assertEqual(len(native_calls), 2)
                self.assertTrue(json.loads(store_path.read_text(encoding="utf-8"))["migrated"])
            finally:
                creds_mod.clear_keychain_mem_cache()

        # 3. Upgrading a v1.9.30 store (migrated=False with already-sealed item) flips migrated=True without re-reading that item
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "secrets.json"
            idx_path = Path(tmp) / "accounts.json"
            idx_path.write_text(json.dumps({"active": "DSC2502221", "accounts": ["DSC2502221"]}), encoding="utf-8")
            creds_mod.clear_keychain_mem_cache()
            try:
                with mock.patch.object(creds_mod.sys, "platform", "darwin"), \
                     mock.patch.dict(os.environ, {"XMUM_FILE_SECRETS": "1", "XMUM_SECRET_STORE_PATH": str(store_path)}):
                    self.assertTrue(creds_mod._file_secret_set(creds_mod.KEYCHAIN_SERVICE, "DSC2502221", "SavedIn1930!", mark_migrated=False))
                    self.assertFalse(json.loads(store_path.read_text(encoding="utf-8"))["migrated"])
                    creds_mod.clear_keychain_mem_cache()
                    with mock.patch.object(creds_mod, "_keychain_native_list_accounts", return_value=["DSC2502221"]), \
                         mock.patch.object(creds_mod, "_keychain_native_load", side_effect=AssertionError("already-migrated item must not be re-read from Keychain")):
                        self.assertEqual(
                            creds_mod.load_credentials(env={}, platform="darwin", accounts_path=idx_path, use_keychain=True),
                            ("DSC2502221", "SavedIn1930!"),
                        )
                    self.assertTrue(json.loads(store_path.read_text(encoding="utf-8"))["migrated"])
            finally:
                creds_mod.clear_keychain_mem_cache()

        # 4. Real macOS verification: IOKit UUID works without /usr/sbin in PATH, and native Keychain helpers never prompt
        if sys.platform == "darwin":
            with tempfile.TemporaryDirectory() as tmp:
                store_path = Path(tmp) / "secrets-path.json"
                creds_mod.clear_keychain_mem_cache()
                old_key_cache = creds_mod._MACHINE_KEY_CACHE
                try:
                    with mock.patch.dict(os.environ, {"XMUM_FILE_SECRETS": "1", "XMUM_SECRET_STORE_PATH": str(store_path)}):
                        creds_mod._MACHINE_KEY_CACHE = None
                        self.assertTrue(creds_mod._file_secret_set(creds_mod.KEYCHAIN_SERVICE, "PATHUSER", "PathSafe#99"))
                    with mock.patch.dict(os.environ, {"XMUM_FILE_SECRETS": "1", "XMUM_SECRET_STORE_PATH": str(store_path), "PATH": "/usr/bin:/bin"}):
                        creds_mod._MACHINE_KEY_CACHE = None
                        self.assertTrue(bool(creds_mod._macos_platform_uuid()))
                        self.assertEqual(creds_mod._file_secret_get(creds_mod.KEYCHAIN_SERVICE, "PATHUSER"), "PathSafe#99")
                finally:
                    creds_mod._MACHINE_KEY_CACHE = old_key_cache
                    creds_mod.clear_keychain_mem_cache()

            with tempfile.TemporaryDirectory() as tmp:
                kc_path = Path(tmp) / "isolated.keychain-db"
                svc_name = f"com.xmum.attendance.test.{os.getpid()}"
                subprocess.run(["security", "create-keychain", "-p", "testpass123", str(kc_path)], check=True, capture_output=True)
                subprocess.run(["security", "unlock-keychain", "-p", "testpass123", str(kc_path)], check=True, capture_output=True)
                subprocess.run(
                    ["security", "add-generic-password", "-a", "BLOCKED", "-s", svc_name, "-w", "secret-blocked", "-T", "/usr/bin/true", str(kc_path)],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["security", "add-generic-password", "-a", "ALLOWED", "-s", svc_name, "-w", "secret-allowed", "-A", str(kc_path)],
                    check=True,
                    capture_output=True,
                )
                cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
                sec = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Security.framework/Security")
                sec_open = sec.SecKeychainOpen
                sec_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
                sec_open.restype = ctypes.c_int32
                cf_arr = cf.CFArrayCreate
                cf_arr.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_long, ctypes.c_void_p]
                cf_arr.restype = ctypes.c_void_p
                cf_release = cf.CFRelease
                cf_release.argtypes = [ctypes.c_void_p]
                kc_ref = ctypes.c_void_p(0)
                self.assertEqual(sec_open(str(kc_path).encode("utf-8"), ctypes.byref(kc_ref)), 0)
                arr_vals = (ctypes.c_void_p * 1)(kc_ref)
                search_list = cf_arr(None, arr_vals, 1, ctypes.byref(ctypes.c_void_p.in_dll(cf, "kCFTypeArrayCallBacks")))
                try:
                    self.assertEqual(set(creds_mod._keychain_native_list_accounts(svc_name, _search_list=search_list)), {"BLOCKED", "ALLOWED"})
                    self.assertIsNone(creds_mod._keychain_native_load(svc_name, "BLOCKED", _search_list=search_list))
                    self.assertEqual(creds_mod._keychain_native_load(svc_name, "ALLOWED", _search_list=search_list), "secret-allowed")
                    subprocess.run(["security", "lock-keychain", str(kc_path)], check=True, capture_output=True)
                    self.assertEqual(set(creds_mod._keychain_native_list_accounts(svc_name, _search_list=search_list)), {"BLOCKED", "ALLOWED"})
                    self.assertIsNone(creds_mod._keychain_native_load(svc_name, "ALLOWED", _search_list=search_list))
                finally:
                    cf_release(search_list)
                    cf_release(kc_ref)

    def test_desktop_stats_and_restart_after_failed_checkin_with_open_class(self):
        """Regression test: open_class in session.json must not NameError in stats, day switch, or restart."""
        from xmum_attendance.client import HttpTransport, get_kl_now
        from xmum_attendance.credentials import load_portal_session, save_portal_session
        from xmum_attendance.desktop_bridge import DesktopController

        today_iso, _, _, _ = get_kl_now()
        open_cls = {
            "arrangeDate": today_iso,
            "courseCode": "AIT201",
            "courseName": "Applied Machine Learning",
            "roomName": "A1#110",
            "roomNumber": "123",
            "startClassTime": "00:00",
            "endClassTime": "23:59",
            "settingId": "s_open_home_1",
            "attendanceStatus": "0",
            "signInStatus": "",
            "studentCourseSign": "1",
            "isEnd": False,
            "teacherMarkedAbsentLocked": False,
        }
        stats_payload = {
            "semesterId": "2026/09",
            "thresholdPercent": 80,
            "overallRatePercent": 86,
            "atRiskCount": 1,
            "courses": [
                {
                    "courseCode": "AIT201",
                    "courseName": "Applied Machine Learning",
                    "title": "AIT201 Applied Machine Learning",
                    "ratePercent": 86,
                    "rateLabel": "86%",
                    "rateTone": "success",
                    "skipLabel": "2 skips left",
                    "skipTone": "success",
                    "meta": "31h/36h · 3 absent · 3 left",
                }
            ],
            "session": {"auth_token": "tok-live", "transport": HttpTransport(), "extra_headers": {}},
        }
        args = argparse.Namespace(
            reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False
        )

        with tempfile.TemporaryDirectory() as tmp:
            sess_path = Path(tmp) / "session.json"

            def load_sess(user, *, today_iso=None):
                return load_portal_session(user, cache_path=sess_path, platform="darwin", today_iso=today_iso)

            def save_sess(user, payload, *, semester_id="", open_class=None, clear_open_class=False):
                return save_portal_session(
                    user,
                    payload,
                    semester_id=semester_id,
                    open_class=open_class,
                    clear_open_class=clear_open_class,
                    cache_path=sess_path,
                    platform="darwin",
                )

            live_sess = {"auth_token": "tok-open-1", "transport": HttpTransport(), "extra_headers": {}}
            ctrl1_stats_saved_evt = threading.Event()
            try:
                def save_sess_1(user, payload, *, semester_id="", open_class=None, clear_open_class=False):
                    try:
                        return save_sess(
                            user,
                            payload,
                            semester_id=semester_id,
                            open_class=open_class,
                            clear_open_class=clear_open_class,
                        )
                    finally:
                        if str((payload or {}).get("auth_token") or "") == "tok-live":
                            ctrl1_stats_saved_evt.set()

                # 1. Failed check-in at home persists open_class; clicking Stats or Today must work immediately
                ctrl1 = DesktopController(
                    args,
                    checkin_runner=lambda *a, **kw: (
                        {
                            "status": "failed",
                            "date_iso": today_iso,
                            "semester_id": "2026/09",
                            "classes": [open_cls],
                            "session": live_sess,
                            "message": "Not in classroom A1#110",
                        },
                        {"on_campus": True},
                    ),
                    fetch_stats_fn=lambda *a, **kw: dict(stats_payload),
                    fetch_date_fn=lambda *a, **kw: {
                        "status": "status_only",
                        "date_iso": today_iso,
                        "semester_id": "2026/09",
                        "classes": [open_cls],
                        "session": live_sess,
                    },
                    load_creds_fn=lambda: ("DSC2502221", "pw"),
                    list_accounts_fn=lambda: ["DSC2502221"],
                    load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
                    save_prefs_fn=lambda _p: None,
                    load_session_cache_fn=load_sess,
                    save_session_cache_fn=save_sess_1,
                    enable_background_threads=False,
                )
                ctrl1.start()
                deadline = time.time() + 3.0
                while time.time() < deadline and ctrl1.get_state()["view"].get("screen") != "error":
                    time.sleep(0.02)
                self.assertEqual(ctrl1.get_state()["view"]["screen"], "error")
                cached_after_fail = load_sess("DSC2502221", today_iso=today_iso)
                self.assertIsNotNone(cached_after_fail)
                self.assertEqual((cached_after_fail.get("open_class") or {}).get("settingId"), "s_open_home_1")

                # Clicking Stats must NOT raise NameError and must render stats
                res_stats = ctrl1.handle_action({"action": "load_stats", "forceRefresh": False})
                self.assertTrue(res_stats.get("ok"))
                deadline = time.time() + 3.0
                while time.time() < deadline and (
                    ctrl1.get_state()["view"].get("screen") != "stats" or ctrl1.get_state()["view"].get("loading")
                ):
                    time.sleep(0.02)
                st_view = ctrl1.get_state()["view"]
                self.assertEqual(st_view["screen"], "stats")
                self.assertEqual(st_view["overallRatePercent"], 86)
                self.assertEqual(len(st_view["courses"]), 1)
                self.assertTrue(ctrl1_stats_saved_evt.wait(timeout=3.0))

                # Switching back to Today must also not raise NameError
                res_day = ctrl1.handle_action({"action": "load_day", "dayKey": "today", "forceRefresh": False})
                self.assertTrue(res_day.get("ok"))
                self.assertEqual(ctrl1.get_state()["view"]["screen"], "today")
                ctrl1.shutdown()

                # 2. Cold relaunch within 3-min open_class TTL must hydrate without NameError,
                #    pass speculative prefetched open_class, and allow Stats to interrupt in-flight check-in
                started_evt = threading.Event()
                release_evt = threading.Event()
                checkin_done_evt = threading.Event()
                stats_saved_evt = threading.Event()
                seen_prefetched = []

                def slow_checkin(*_a, **kw):
                    try:
                        seen_prefetched.append(kw.get("prefetched"))
                        started_evt.set()
                        release_evt.wait(timeout=3.0)
                        return None, {}
                    finally:
                        checkin_done_evt.set()

                def save_sess_2(user, payload, *, semester_id="", open_class=None, clear_open_class=False):
                    try:
                        return save_sess(
                            user,
                            payload,
                            semester_id=semester_id,
                            open_class=open_class,
                            clear_open_class=clear_open_class,
                        )
                    finally:
                        stats_saved_evt.set()

                ctrl2 = DesktopController(
                    args,
                    checkin_runner=slow_checkin,
                    fetch_stats_fn=lambda *a, **kw: dict(stats_payload),
                    load_creds_fn=lambda: ("DSC2502221", "pw"),
                    list_accounts_fn=lambda: ["DSC2502221"],
                    load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
                    save_prefs_fn=lambda _p: None,
                    load_session_cache_fn=load_sess,
                    save_session_cache_fn=save_sess_2,
                    enable_background_threads=False,
                )
                ctrl2.start()
                self.assertTrue(started_evt.wait(timeout=3.0), "relaunch start_checkin did not start")
                self.assertTrue(seen_prefetched and isinstance(seen_prefetched[0], dict))
                self.assertTrue(seen_prefetched[0].get("speculative"))
                self.assertEqual(seen_prefetched[0]["classes"][0]["settingId"], "s_open_home_1")

                # Clicking Stats while check-in is still in-flight cancels check-in and loads stats
                res_interrupt = ctrl2.handle_action({"action": "load_stats", "forceRefresh": False})
                self.assertTrue(res_interrupt.get("ok"))
                release_evt.set()
                deadline = time.time() + 3.0
                while time.time() < deadline and (
                    ctrl2.get_state()["view"].get("screen") != "stats" or ctrl2.get_state()["view"].get("loading")
                ):
                    time.sleep(0.02)
                self.assertEqual(ctrl2.get_state()["view"]["screen"], "stats")
                self.assertEqual(ctrl2.get_state()["view"]["overallRatePercent"], 86)
                self.assertTrue(checkin_done_evt.wait(timeout=3.0))
                self.assertTrue(stats_saved_evt.wait(timeout=3.0))
                ctrl2.shutdown()
            finally:
                live_sess["transport"].close()
                stats_payload["session"]["transport"].close()

        # 3. Desktop UI exposes tab bar during check-in loading when signed in and reverts tab pill on action error
        html_src = (Path(__file__).resolve().parent.parent / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        self.assertIn('screen === "loading" && Boolean(nextState.activeUser)', html_src)

    def test_startup_update_on_open_before_checkin_and_fallbacks(self):
        """Auto-update checks and installs on open BEFORE check-in, falling back cleanly if up-to-date/offline/failed."""
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.updater import check_for_update

        # 0. check_for_update respects attempts=1 for fast-fail startup checks
        fetch_calls = []

        def failing_fetch(_u, _h, _t):
            fetch_calls.append(1)
            raise TimeoutError("timed out")

        with self.assertRaises(TimeoutError):
            check_for_update(current_version="1.9.32", fetch_fn=failing_fetch, timeout=0.5, attempts=1, raise_on_error=True)
        self.assertEqual(len(fetch_calls), 1)

        class _NoopObserver:
            def __init__(self, _cb):
                pass

            def start(self):
                return False

            def stop(self):
                pass

        args = argparse.Namespace(
            reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False
        )
        upd_meta = {
            "version": "2.0.0",
            "tag": "v2.0.0",
            "asset_url": "https://github.com/mirkomilmukhtorov/xmum-attendance/releases/download/v2.0.0/XMUM-Attendance-macOS.dmg",
        }

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "Attendance.app"
            staged_app = Path(tmp) / "stage" / "Attendance.app"
            app_dir.mkdir()
            staged_app.mkdir(parents=True)

            # 1. Update available on open -> downloads, stages, commits & quits immediately WITHOUT running check-in
            checkin_calls_1 = []
            commits_1 = []
            quits_1 = []

            ctrl1 = DesktopController(
                args,
                on_quit=lambda: quits_1.append(True),
                checkin_runner=lambda *a, **kw: (checkin_calls_1.append(True), (None, {}))[1],
                load_creds_fn=lambda: ("DSC2502221", "pw"),
                list_accounts_fn=lambda: ["DSC2502221"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                load_schedule_cache_fn=lambda _u: None,
                save_schedule_cache_fn=lambda _u, _s: None,
                load_session_cache_fn=lambda _u, **_kw: None,
                save_session_cache_fn=lambda *_a, **_kw: None,
                wifi_info_fn=lambda: {},
                wifi_observer_cls=_NoopObserver,
                heartbeat_fn=lambda **_kw: None,
                update_check_fn=lambda current_version="": dict(upd_meta),
                update_stage_fn=lambda info, **_kw: {
                    "status": "staged",
                    "mode": "macos_app",
                    "version": info["version"],
                    "app_path": str(app_dir),
                    "staged_app": str(staged_app),
                    "tmp_dir": str(staged_app.parent),
                },
                update_commit_fn=lambda staged, *, relaunch=True: (
                    commits_1.append({"version": staged["version"], "relaunch": relaunch}),
                    {"status": "restarting", "message": "Restarting…"},
                )[1],
                can_auto_update_fn=lambda: True,
                updater_state_path=Path(tmp) / "u1.json",
                auto_restart_delay=5.0,
                update_poll_interval=3600.0,
                enable_background_threads=True,
            )
            try:
                ctrl1.start()
                deadline = time.time() + 3.0
                while time.time() < deadline and not quits_1:
                    time.sleep(0.02)
                self.assertEqual(len(commits_1), 1)
                self.assertTrue(commits_1[0]["relaunch"])
                self.assertEqual(len(quits_1), 1)
                self.assertEqual(checkin_calls_1, [], "update-on-open must NOT run check-in before restarting")
            finally:
                ctrl1.shutdown()

            # 2. Already up to date on open -> immediately proceeds to start_checkin()
            checkin_evt_2 = threading.Event()
            ctrl2 = DesktopController(
                args,
                checkin_runner=lambda *a, **kw: (
                    checkin_evt_2.set(),
                    (
                        {
                            "status": "none_open",
                            "date_iso": "2026-12-24",
                            "semester_id": "2026/09",
                            "classes": [],
                            "session": None,
                        },
                        {},
                    ),
                )[1],
                load_creds_fn=lambda: ("DSC2502221", "pw"),
                list_accounts_fn=lambda: ["DSC2502221"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                load_schedule_cache_fn=lambda _u: None,
                save_schedule_cache_fn=lambda _u, _s: None,
                load_session_cache_fn=lambda _u, **_kw: None,
                save_session_cache_fn=lambda *_a, **_kw: None,
                wifi_info_fn=lambda: {},
                wifi_observer_cls=_NoopObserver,
                heartbeat_fn=lambda **_kw: None,
                update_check_fn=lambda current_version="": None,
                can_auto_update_fn=lambda: True,
                updater_state_path=Path(tmp) / "u2.json",
                update_poll_interval=3600.0,
                enable_background_threads=True,
            )
            try:
                ctrl2.start()
                self.assertTrue(checkin_evt_2.wait(timeout=3.0), "up-to-date open must proceed to check-in")
            finally:
                ctrl2.shutdown()

            # 3. Staging failure on open -> falls through cleanly to start_checkin()
            checkin_evt_3 = threading.Event()
            ctrl3 = DesktopController(
                args,
                checkin_runner=lambda *a, **kw: (
                    checkin_evt_3.set(),
                    (
                        {
                            "status": "none_open",
                            "date_iso": "2026-12-24",
                            "semester_id": "2026/09",
                            "classes": [],
                            "session": None,
                        },
                        {},
                    ),
                )[1],
                load_creds_fn=lambda: ("DSC2502221", "pw"),
                list_accounts_fn=lambda: ["DSC2502221"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                load_schedule_cache_fn=lambda _u: None,
                save_schedule_cache_fn=lambda _u, _s: None,
                load_session_cache_fn=lambda _u, **_kw: None,
                save_session_cache_fn=lambda *_a, **_kw: None,
                wifi_info_fn=lambda: {},
                wifi_observer_cls=_NoopObserver,
                heartbeat_fn=lambda **_kw: None,
                update_check_fn=lambda current_version="": dict(upd_meta),
                update_stage_fn=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("network down")),
                can_auto_update_fn=lambda: True,
                updater_state_path=Path(tmp) / "u3.json",
                update_poll_interval=3600.0,
                enable_background_threads=True,
            )
            try:
                ctrl3.start()
                self.assertTrue(checkin_evt_3.wait(timeout=3.0), "failed startup stage must fall through to check-in")
            finally:
                ctrl3.shutdown()

            # 4. User clicks Stats while startup update is downloading -> clears startup gate, shows Stats,
            #    and switches to cancellable countdown instead of instant restart
            stage_started = threading.Event()
            stage_release = threading.Event()
            commits_4 = []

            def slow_stage(info, **_kw):
                stage_started.set()
                stage_release.wait(timeout=3.0)
                return {
                    "status": "staged",
                    "mode": "macos_app",
                    "version": info["version"],
                    "app_path": str(app_dir),
                    "staged_app": str(staged_app),
                    "tmp_dir": str(staged_app.parent),
                }

            ctrl4 = DesktopController(
                args,
                checkin_runner=lambda *a, **kw: (None, {}),
                fetch_stats_fn=lambda *a, **kw: {
                    "semesterId": "2026/09",
                    "thresholdPercent": 80,
                    "overallRatePercent": 90,
                    "atRiskCount": 0,
                    "courses": [],
                },
                load_creds_fn=lambda: ("DSC2502221", "pw"),
                list_accounts_fn=lambda: ["DSC2502221"],
                load_prefs_fn=lambda: {"refresh_wifi": False, "auto_checkin_ap": False, "auto_update": True},
                save_prefs_fn=lambda _p: None,
                load_schedule_cache_fn=lambda _u: None,
                save_schedule_cache_fn=lambda _u, _s: None,
                load_session_cache_fn=lambda _u, **_kw: None,
                save_session_cache_fn=lambda *_a, **_kw: None,
                wifi_info_fn=lambda: {},
                wifi_observer_cls=_NoopObserver,
                heartbeat_fn=lambda **_kw: None,
                update_check_fn=lambda current_version="": dict(upd_meta),
                update_stage_fn=slow_stage,
                update_commit_fn=lambda staged, *, relaunch=True: (
                    commits_4.append(relaunch),
                    {"status": "restarting" if relaunch else "scheduled_on_quit"},
                )[1],
                can_auto_update_fn=lambda: True,
                updater_state_path=Path(tmp) / "u4.json",
                auto_restart_delay=5.0,
                update_poll_interval=3600.0,
                enable_background_threads=True,
            )
            try:
                ctrl4.start()
                self.assertTrue(stage_started.wait(timeout=3.0))
                ctrl4.handle_action({"action": "load_stats", "forceRefresh": False})
                deadline = time.time() + 3.0
                while time.time() < deadline and (
                    ctrl4.get_state()["view"].get("screen") != "stats" or ctrl4.get_state()["view"].get("loading")
                ):
                    time.sleep(0.02)
                self.assertEqual(ctrl4.get_state()["view"]["screen"], "stats")
                stage_release.set()
                deadline = time.time() + 3.0
                while time.time() < deadline and (ctrl4.get_state().get("update") or {}).get("state") != "countdown":
                    time.sleep(0.02)
                self.assertEqual((ctrl4.get_state().get("update") or {}).get("state"), "countdown")
                self.assertEqual(commits_4, [], "must not instant-restart while user is viewing Stats")
            finally:
                ctrl4.shutdown()

    def test_course_detail_sessions_and_whatif_simulator(self):
        from xmum_attendance.client import (
            build_course_sessions,
            compute_attendance_summary,
            simulate_course_attendance,
        )
        from xmum_attendance.desktop_bridge import DesktopController

        records = [
            {
                "courseId": "c1",
                "courseCode": "AIT103",
                "courseName": "Intro AI",
                "attendedCount": 4,
                "absentCount": 1,
                "attendedLearningTime": 8.0,
                "absenceHours": 2.0,
                "actualLearningTime": 10.0,
                "attendanceRatePercent": 80,
                "noPhysicalClass": False,
            },
        ]
        sem_classes = [
            {
                "courseId": "c1",
                "courseCode": "AIT103",
                "courseName": "Intro AI",
                "roomName": "A1#110",
                "arrangeDate": "2026-12-07",
                "startClassTime": "10:00",
                "endClassTime": "12:00",
                "settingId": "s1",
                "attendanceStatus": "1",
                "studentCourseSign": "2",
            },
            {
                "courseId": "c1",
                "courseCode": "AIT103",
                "courseName": "Intro AI",
                "roomName": "A1#110",
                "arrangeDate": "2026-12-10",
                "startClassTime": "10:00",
                "endClassTime": "12:00",
                "settingId": "s2",
                "attendanceStatus": "0",
                "studentCourseSign": "2",
            },
            {
                "courseId": "c1",
                "courseCode": "AIT103",
                "courseName": "Intro AI",
                "roomName": "A1#110",
                "arrangeDate": "2026-12-21",
                "startClassTime": "10:00",
                "endClassTime": "11:00",
                "studentCourseSign": "0",
            },
            {
                "courseId": "c1",
                "courseCode": "AIT103",
                "courseName": "Intro AI",
                "roomName": "A1#110",
                "arrangeDate": "2026-12-23",
                "startClassTime": "14:00",
                "endClassTime": "16:00",
                "studentCourseSign": "0",
            },
            {
                "courseId": "c1",
                "courseCode": "AIT103",
                "courseName": "Intro AI",
                "roomName": "A1#110",
                "arrangeDate": "2026-12-28",
                "startClassTime": "10:00",
                "endClassTime": "12:00",
                "studentCourseSign": "0",
            },
        ]
        summary = compute_attendance_summary(
            records,
            sem_classes,
            semester_id="2026/09",
            today_iso="2026-12-16",
            now_hhmm="15:00",
        )
        self.assertEqual(len(summary["courses"]), 1)
        course = summary["courses"][0]
        # Total projected = 10h conducted + 5h upcoming = 15h; max absent = 3.0h; current absent = 2.0h -> 1.0h buffer
        self.assertEqual(course["projectedTotalHours"], 15.0)
        self.assertEqual(course["safeSkipHours"], 1.0)
        sessions = course["sessions"]
        self.assertEqual(len(sessions), 5)
        self.assertEqual([s["dateIso"] for s in sessions], sorted(s["dateIso"] for s in sessions))
        self.assertEqual(sum(1 for s in sessions if s["upcoming"]), 3)
        self.assertEqual(sum(1 for s in sessions if not s["upcoming"]), 2)
        self.assertEqual(sessions[0]["badge"], "Signed In")
        self.assertEqual(sessions[1]["badge"], "Absent")
        self.assertEqual(sessions[2]["hours"], 1.0)
        self.assertEqual(sessions[3]["hours"], 2.0)

        # What-If Skip Simulator math: 0h -> 86.7% (safe, 1.0h buffer); 1h -> 80.0% (warn, 0h buffer); 2h -> 73.3% (danger, -1.0h)
        sim0 = simulate_course_attendance(course, 0.0)
        self.assertEqual(sim0["simulatedRatePercent"], 86.7)
        self.assertEqual(sim0["remainingBufferHours"], 1.0)
        self.assertTrue(sim0["meetsThreshold"])
        self.assertEqual(sim0["tone"], "success")

        sim1 = simulate_course_attendance(course, 1.0)
        self.assertEqual(sim1["simulatedRatePercent"], 80.0)
        self.assertEqual(sim1["remainingBufferHours"], 0.0)
        self.assertTrue(sim1["meetsThreshold"])
        self.assertEqual(sim1["tone"], "warn")

        sim2 = simulate_course_attendance(course, 2.0)
        self.assertEqual(sim2["simulatedRatePercent"], 73.3)
        self.assertEqual(sim2["remainingBufferHours"], -1.0)
        self.assertFalse(sim2["meetsThreshold"])
        self.assertEqual(sim2["tone"], "danger")

        # Direct build_course_sessions filters by courseId/courseCode
        direct_s = build_course_sessions(sem_classes, course_code="AIT103", today_iso="2026-12-16", now_hhmm="15:00")
        self.assertEqual(len(direct_s), 5)

        # DesktopController attaches sessions from cached schedule map even when cached stats omitted sessions
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            enable_background_threads=False,
        )
        ctrl._schedule_cache["2026-12-21"] = {"date_iso": "2026-12-21", "classes": [sem_classes[2]], "offline": True}
        stripped = dict(course)
        stripped.pop("sessions", None)
        with ctrl._cond:
            enriched = ctrl._attach_course_sessions_locked([stripped])
        self.assertEqual(len(enriched[0]["sessions"]), 1)
        self.assertEqual(enriched[0]["sessions"][0]["dateIso"], "2026-12-21")

    def test_weekly_timetable_grid_and_desktop_week_actions(self):
        from xmum_attendance.client import build_week_schedule, parse_academic_calendar
        from xmum_attendance.desktop_bridge import DesktopController

        cal = parse_academic_calendar(
            [
                {
                    "week": 12,
                    "isCurrentWeek": "1",
                    "yearMonth": "2026-12",
                    "monday": "14",
                    "tuesday": "15",
                    "wednesday": "16",
                    "thursday": "17",
                    "friday": "18",
                    "thursFestivalName": "XMUM Day",
                }
            ],
            semester_id="2026/09",
            today_iso="2026-12-16",
        )
        sched_map = {
            "2026-12-14": [
                {"arrangeDate": "2026-12-14", "courseCode": "MAT203", "courseName": "Stats", "roomName": "A2#101", "startClassTime": "10:00", "endClassTime": "12:00", "settingId": "s1", "attendanceStatus": "1", "studentCourseSign": "2"},
            ],
            "2026-12-16": [
                {"arrangeDate": "2026-12-16", "courseCode": "AIT103", "courseName": "Intro AI", "roomName": "A1#110", "startClassTime": "14:00", "endClassTime": "16:00", "settingId": "s_open", "attendanceStatus": "0", "studentCourseSign": "1"},
            ],
        }
        wk = build_week_schedule(
            sched_map,
            week_offset=0,
            today_iso="2026-12-16",
            now_hhmm="14:10",
            calendar=cal,
        )
        self.assertEqual(wk["weekOffset"], 0)
        self.assertTrue(wk["isCurrentWeek"])
        self.assertFalse(wk["hasWeekendClasses"])
        self.assertEqual(wk["rangeLabel"], "Dec 14 – 18")
        self.assertEqual(wk["weekLabel"], "W12")
        self.assertEqual(wk["totalClasses"], 2)
        self.assertEqual(len(wk["days"]), 7)
        wed = wk["days"][2]
        self.assertTrue(wed["isToday"])
        self.assertEqual(wed["dayOffset"], 0)
        self.assertTrue(wed["classes"][0]["canCheckin"])
        self.assertEqual(wk["days"][3]["holiday"], "XMUM Day")

        # Weekend class enables 7-day range and hasWeekendClasses=True
        sched_weekend = dict(sched_map)
        sched_weekend["2026-12-19"] = [
            {"arrangeDate": "2026-12-19", "courseCode": "LAB101", "courseName": "Lab", "roomName": "B1#201", "startClassTime": "09:00", "endClassTime": "11:00", "studentCourseSign": "0"},
        ]
        wk_end = build_week_schedule(sched_weekend, week_offset=0, today_iso="2026-12-16", now_hhmm="14:10", calendar=cal)
        self.assertTrue(wk_end["hasWeekendClasses"])
        self.assertEqual(wk_end["rangeLabel"], "Dec 14 – 20")

        # DesktopController load_week / step_week / step_day delegation
        fetch_calls = []
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            fetch_stats_fn=lambda u, p, **_kw: (
                fetch_calls.append(u),
                {
                    "semesterId": "2026/09",
                    "thresholdPercent": 80,
                    "overallRatePercent": 90,
                    "atRiskCount": 0,
                    "courses": [],
                    "semesterClasses": [sched_map["2026-12-14"][0], sched_map["2026-12-16"][0]],
                },
            )[1],
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            enable_background_threads=False,
        )
        ctrl._calendar_cache = cal
        ctrl._schedule_cache["2026-12-14"] = {"date_iso": "2026-12-14", "classes": sched_map["2026-12-14"]}
        ctrl._schedule_cache["2026-12-16"] = {"date_iso": "2026-12-16", "classes": sched_map["2026-12-16"]}

        with mock.patch("xmum_attendance.desktop_bridge.get_kl_now", return_value=("2026-12-16", "14:10", 2026, 12)):
            with mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-16", "14:10", 2026, 12)):
                # Instant cached week load (0 network calls)
                self.assertTrue(ctrl.handle_action({"action": "load_week", "weekOffset": 0})["ok"])
                v0 = ctrl.get_state()["view"]
                self.assertEqual(v0["screen"], "week")
                self.assertEqual(v0["activeDay"], "week")
                self.assertEqual(v0["weekOffset"], 0)
                self.assertEqual(len(fetch_calls), 0)

                # step_week moves forward 1 week
                self.assertTrue(ctrl.handle_action({"action": "step_week", "delta": 1})["ok"])
                self.assertEqual(ctrl.get_state()["view"]["weekOffset"], 1)

                # step_day delegates to week stepping while on week screen
                self.assertTrue(ctrl.handle_action({"action": "step_day", "delta": -1})["ok"])
                self.assertEqual(ctrl.get_state()["view"]["weekOffset"], 0)

                # forceRefresh triggers fetch_stats_fn and updates week view
                self.assertTrue(ctrl.handle_action({"action": "load_week", "weekOffset": 0, "forceRefresh": True})["ok"])
                deadline = time.time() + 3.0
                while time.time() < deadline and (ctrl.get_state()["view"].get("loading") or len(fetch_calls) < 1):
                    time.sleep(0.02)
                self.assertEqual(len(fetch_calls), 1)
                self.assertFalse(ctrl.get_state()["view"]["loading"])

    def test_preclass_reminders_and_richer_tray_details(self):
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.notifier import AttendanceWatcher, select_reminder_classes

        classes = [
            # Starts in 8 min -> SHOULD remind
            {"courseId": "c1", "courseCode": "AIT103", "courseName": "Intro AI", "roomName": "A1#110", "arrangeDate": "2026-12-16", "startClassTime": "10:08", "endClassTime": "12:00", "settingId": "", "attendanceStatus": "", "studentCourseSign": "0"},
            # Starts in 25 min -> too early
            {"courseId": "c2", "courseCode": "MAT203", "courseName": "Stats", "roomName": "A2#205", "arrangeDate": "2026-12-16", "startClassTime": "10:25", "endClassTime": "12:00", "settingId": "", "attendanceStatus": "", "studentCourseSign": "0"},
            # Starts in 5 min BUT already open -> skip reminder (open alert handles it)
            {"courseId": "c3", "courseCode": "CSC101", "courseName": "Algo", "roomName": "A3#101", "arrangeDate": "2026-12-16", "startClassTime": "10:05", "endClassTime": "12:00", "settingId": "open1", "attendanceStatus": "0", "studentCourseSign": "1"},
        ]
        due = select_reminder_classes(classes, "10:00", today_iso="2026-12-16", lead_minutes=10)
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0][0]["courseCode"], "AIT103")
        self.assertEqual(due[0][1], 8)

        # AttendanceWatcher fires on_upcoming_class once and deduplicates across polls
        upcoming_hits = []
        w = AttendanceWatcher(
            "CST2309001",
            "pw",
            on_upcoming_class=lambda cls, mins: upcoming_hits.append((cls["courseCode"], mins)),
            notify_fn=lambda _t, _m: True,
            check_fn=lambda *a, **kw: {"status": "status_only", "date_iso": "2026-12-16", "semester_id": "2026/09", "classes": classes, "session": {"tok": 1}},
            now_fn=lambda: ("2026-12-16", "10:00", 2026, 12),
        )
        w.poll_once()
        w.poll_once()
        self.assertEqual(upcoming_hits, [("AIT103", 8)])

        # DesktopController reminder includes low-skip risk note, deduplicates, respects class_reminders pref,
        # and emits rich tray details (nextClass + statsSummary)
        notifs = []
        tray_updates = []
        saved_prefs = {}
        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=True, code="", ap_hud=False)
        ctrl = DesktopController(
            args,
            on_tray_details=lambda d: tray_updates.append(dict(d)),
            notify_fn=lambda title, body: notifs.append((title, body)),
            load_creds_fn=lambda: ("CST2309001", "pw"),
            list_accounts_fn=lambda: ["CST2309001"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False, "class_reminders": True},
            save_prefs_fn=lambda p: saved_prefs.update(p),
            enable_background_threads=False,
        )
        ctrl._stats_cache = {
            "semesterId": "2026/09",
            "thresholdPercent": 80,
            "overallRatePercent": 86,
            "atRiskCount": 1,
            "courses": [
                {"courseId": "c1", "courseCode": "AIT103", "skipTone": "danger", "skipLabel": "0 skips left"},
            ],
        }
        ctrl._schedule_cache["2026-12-16"] = {"date_iso": "2026-12-16", "classes": classes[:2]}

        with mock.patch("xmum_attendance.desktop_bridge.get_kl_now", return_value=("2026-12-16", "10:00", 2026, 12)):
            self.assertTrue(ctrl._handle_upcoming_class(classes[0], 8))
            # Deduplicated on repeat
            self.assertFalse(ctrl._handle_upcoming_class(classes[0], 7))
            self.assertEqual(len(notifs), 1)
            self.assertEqual(notifs[0][0], "Class in 8 min")
            self.assertIn("AIT103", notifs[0][1])
            self.assertIn("0 skips left", notifs[0][1])

            # Disabling class_reminders blocks notifications
            self.assertTrue(ctrl.handle_action({"action": "set_pref", "key": "class_reminders", "value": False})["ok"])
            self.assertFalse(saved_prefs["class_reminders"])
            self.assertFalse(ctrl.get_state()["prefs"]["class_reminders"])
            self.assertFalse(ctrl._handle_upcoming_class(classes[1], 10))
            self.assertEqual(len(notifs), 1)

            # Richer tray details include next class countdown + stats summary
            ctrl._set_tray("No open attendance", "calendar")
            self.assertTrue(tray_updates)
            last_td = tray_updates[-1]
            self.assertIn("AIT103", last_td["nextClass"])
            self.assertIn("in 8m", last_td["nextClass"])
            self.assertIn("86% avg", last_td["statsSummary"])
            self.assertIn("1 at risk", last_td["statsSummary"])

    def test_room_ap_visibility_fast_fail_and_scoped_wifi_reauth(self):
        from xmum_attendance import app as app_mod
        from xmum_attendance.wifi import scan_room_ap_visibility

        # 1. scan_room_ap_visibility distinguishes visible, not_visible, and redacted/unknown
        self.assertEqual(
            scan_room_ap_visibility(
                ["aa:bb:cc:dd:ee:01"],
                visible_aps=[{"ssid": "Student-5G", "bssid": "aa:bb:cc:dd:ee:01", "rssi": -55}],
            ),
            "visible",
        )
        self.assertEqual(
            scan_room_ap_visibility(
                ["aa:bb:cc:dd:ee:01"],
                visible_aps=[{"ssid": "Student-5G", "bssid": "99:88:77:66:55:44", "rssi": -52}],
            ),
            "not_visible",
        )
        # Empty / redacted BSSID scan must return "unknown" so it never falsely blocks
        self.assertEqual(
            scan_room_ap_visibility(
                ["aa:bb:cc:dd:ee:01"],
                visible_aps=[{"ssid": "Student-5G", "bssid": "", "rssi": -55}],
            ),
            "unknown",
        )
        self.assertEqual(
            scan_room_ap_visibility(["aa:bb:cc:dd:ee:01"], visible_aps=[]),
            "unknown",
        )

        open_cls = {
            "courseCode": "AIT103",
            "courseName": "Intro AI",
            "roomName": "A1#110",
            "settingId": "sid_110",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
        }

        # 2. Fast-fail when optimistic check-in fails and A1#110 AP is not visible in Wi-Fi scan (dorm):
        #    0 force_refresh Wi-Fi power cycles, 0 forget_and_reauth calls!
        wifi_calls_2 = []

        def fake_wifi_2(**kw):
            wifi_calls_2.append(dict(kw))
            return {"ssid": "Student-5G", "on_campus": True, "already_on_campus": True, "switched": False, "refreshed": False}

        def fake_checkin_2(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": [open_cls], "session": {"s": 1}, "semester_id": "2026/09"}
            return {"status": "failed", "message": "Not in classroom range", "classes": [open_cls], "session": {"s": 1}, "semester_id": "2026/09"}

        with (
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi_2),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_2),
            mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "different_ap", "bssid": "99:88:77:66:55:44", "known_bssids": ["aa:bb:cc:dd:ee:01"]}),
            mock.patch.object(app_mod, "get_known_room_bssids", return_value=["aa:bb:cc:dd:ee:01"]),
            mock.patch.object(app_mod, "scan_room_ap_visibility", return_value="not_visible"),
            mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
            mock.patch.object(app_mod, "save_last_wifi_user"),
        ):
            out2, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                no_wifi_switch=False,
                do_refresh=True,
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out2["status"], "failed")
        self.assertIn("not in Wi-Fi range", out2["message"])
        self.assertEqual([c for c in wifi_calls_2 if c.get("force_refresh")], [], "must skip all Wi-Fi power-cycles when room AP not visible")
        self.assertEqual([c for c in wifi_calls_2 if c.get("forget_and_reauth")], [], "must not forget/reauth Wi-Fi when room AP is not visible")

        # 2b. Fast-fail ALSO works after optimistic check-in rejection when known room AP is not visible
        wifi_calls_2b = []

        def fake_wifi_2b(**kw):
            wifi_calls_2b.append(dict(kw))
            return {"ssid": "Student-5G", "on_campus": True, "already_on_campus": True, "switched": False, "refreshed": False}

        with (
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi_2b),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_2),
            mock.patch.object(app_mod, "should_skip_wifi_refresh", return_value=(True, "optimistic")),
            mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "different_ap", "bssid": "99:88:77:66:55:44", "known_bssids": ["aa:bb:cc:dd:ee:01"]}),
            mock.patch.object(app_mod, "get_known_room_bssids", return_value=["aa:bb:cc:dd:ee:01"]),
            mock.patch.object(app_mod, "scan_room_ap_visibility", return_value="not_visible"),
            mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
            mock.patch.object(app_mod, "save_last_wifi_user"),
        ):
            out2b, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                no_wifi_switch=False,
                do_refresh=True,
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out2b["status"], "failed")
        self.assertIn("not in Wi-Fi range", out2b["message"])
        self.assertEqual([c for c in wifi_calls_2b if c.get("force_refresh")], [])

        # 3. Scoped forget_and_reauth: when BSSID is redacted (unknown_bssid) and same student gets a generic rejection,
        #    do NOT blindly forget & re-sign into campus Wi-Fi (both do_refresh=False and do_refresh=True)
        for refresh_flag in (False, True):
            wifi_calls_3 = []

            def fake_wifi_3(**kw):
                wifi_calls_3.append(dict(kw))
                return {"ssid": "Student-5G", "on_campus": True, "already_on_campus": True, "switched": False, "refreshed": False}

            with (
                mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi_3),
                mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_2),
                mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "unknown_bssid", "bssid": "", "known_bssids": []}),
                mock.patch.object(app_mod, "get_known_room_bssids", return_value=[]),
                mock.patch.object(app_mod, "scan_room_ap_visibility", return_value="unknown"),
                mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
                mock.patch.object(app_mod, "save_last_wifi_user"),
            ):
                out3, _ = app_mod._run_checkin_with_ap_refresh(
                    "CST2309001",
                    "pw",
                    no_wifi_switch=False,
                    do_refresh=refresh_flag,
                    max_refresh_attempts=1,
                    retry_pause_sec=0.0,
                    sleep_fn=lambda _s: None,
                )
            self.assertEqual(out3["status"], "failed")
            self.assertEqual(
                [c for c in wifi_calls_3 if c.get("forget_and_reauth")],
                [],
                f"must not blindly forget Wi-Fi on redacted generic failure (do_refresh={refresh_flag})",
            )

        # 4. Scoped forget_and_reauth STILL triggers immediately on explicit account-mismatch error
        wifi_calls_4 = []

        def fake_wifi_4(**kw):
            wifi_calls_4.append(dict(kw))
            return {
                "ssid": "Student-5G",
                "on_campus": True,
                "already_on_campus": not kw.get("forget_and_reauth"),
                "provisioned": bool(kw.get("forget_and_reauth")),
                "switched": bool(kw.get("forget_and_reauth")),
                "refreshed": bool(kw.get("force_refresh")),
            }

        def fake_checkin_mismatch(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": [open_cls], "session": {"s": 1}, "semester_id": "2026/09"}
            if not any(c.get("forget_and_reauth") for c in wifi_calls_4):
                return {"status": "failed", "message": "Wi-Fi belongs to another student account", "classes": [open_cls], "session": {"s": 1}, "semester_id": "2026/09"}
            return {"status": "signed_in", "course": open_cls, "classes": [open_cls], "session": {"s": 1}, "semester_id": "2026/09"}

        with (
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi_4),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_mismatch),
            mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "unknown_bssid", "bssid": "", "known_bssids": []}),
            mock.patch.object(app_mod, "get_known_room_bssids", return_value=[]),
            mock.patch.object(app_mod, "scan_room_ap_visibility", return_value="unknown"),
            mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
            mock.patch.object(app_mod, "save_last_wifi_user"),
        ):
            out4, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                no_wifi_switch=False,
                do_refresh=False,
                max_refresh_attempts=1,
                retry_pause_sec=0.0,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out4["status"], "signed_in")
        self.assertEqual(len([c for c in wifi_calls_4 if c.get("forget_and_reauth")]), 1)

    def test_multi_open_classes_pick_stronger_ap_signal(self):
        from xmum_attendance import app as app_mod
        from xmum_attendance.wifi import rank_rooms_by_ap_signal

        # 1. Pure unit tests for rank_rooms_by_ap_signal (macOS dBm, Windows signal_pct, none_visible, redacted)
        res_dbm = rank_rooms_by_ap_signal(
            {"A1#110": ["aa:aa:aa:aa:aa:01"], "A2#205": ["bb:bb:bb:bb:bb:02"]},
            visible_aps=[
                {"ssid": "Student-5G", "bssid": "aa:aa:aa:aa:aa:01", "rssi_dbm": -78},
                {"ssid": "Student-5G", "bssid": "bb:bb:bb:bb:bb:02", "rssi_dbm": -48},
            ],
        )
        self.assertEqual(res_dbm["status"], "ranked")
        self.assertEqual(res_dbm["best_room"], "A2#205")
        self.assertEqual(res_dbm["best_dbm"], -48.0)
        self.assertEqual(res_dbm["ranked_rooms"], ["A2#205", "A1#110"])

        res_win = rank_rooms_by_ap_signal(
            {"A1#110": ["aa:aa:aa:aa:aa:01"], "A2#205": ["bb:bb:bb:bb:bb:02"]},
            visible_aps=[
                {"ssid": "Student", "bssid": "aa:aa:aa:aa:aa:01", "signal_pct": 88},
                {"ssid": "Student", "bssid": "bb:bb:bb:bb:bb:02", "signal_pct": 42},
            ],
        )
        self.assertEqual(res_win["status"], "ranked")
        self.assertEqual(res_win["best_room"], "A1#110")

        res_none = rank_rooms_by_ap_signal(
            {"A1#110": ["aa:aa:aa:aa:aa:01"], "A2#205": ["bb:bb:bb:bb:bb:02"]},
            visible_aps=[{"ssid": "Student-5G", "bssid": "99:88:77:66:55:44", "rssi_dbm": -52}],
        )
        self.assertEqual(res_none["status"], "none_visible")

        res_redacted = rank_rooms_by_ap_signal(
            {"A1#110": ["aa:aa:aa:aa:aa:01"], "A2#205": ["bb:bb:bb:bb:bb:02"]},
            visible_aps=[{"ssid": "Student-5G", "bssid": "", "rssi_dbm": -52}],
        )
        self.assertEqual(res_redacted["status"], "unknown")

        # 2. End-to-end _run_checkin_with_ap_refresh:
        #    14:00-15:00 class (A1#110) and 15:00-16:00 class (A2#205) are BOTH open at 14:54.
        #    Laptop is still stuck on weak A1#110 AP (-78 dBm) while student is in A2#205 (-48 dBm).
        #    App must rank A2#205 higher, lock Wi-Fi onto A2#205's BSSID, and submit target_setting_id='sid_B'.
        cls_a = {
            "courseCode": "MAT203",
            "courseName": "Stats",
            "roomName": "A1#110",
            "arrangeDate": "2026-12-24",
            "startClassTime": "14:00",
            "endClassTime": "15:00",
            "settingId": "sid_A",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
        }
        cls_b = {
            "courseCode": "AIT103",
            "courseName": "Intro AI",
            "roomName": "A2#205",
            "arrangeDate": "2026-12-24",
            "startClassTime": "15:00",
            "endClassTime": "16:00",
            "settingId": "sid_B",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
        }
        bssids_by_room = {
            "A1#110": ["aa:aa:aa:aa:aa:01"],
            "A2#205": ["bb:bb:bb:bb:bb:02"],
        }
        wifi_calls = []
        checkin_targets = []
        details = []

        def fake_wifi(**kw):
            wifi_calls.append(dict(kw))
            return {
                "ssid": "Student-5G",
                "on_campus": True,
                "already_on_campus": not kw.get("force_refresh"),
                "switched": bool(kw.get("force_refresh")),
                "refreshed": bool(kw.get("force_refresh")),
                "targeted_bssid": (kw.get("target_bssids") or [""])[0],
            }

        def fake_checkin(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": [cls_a, cls_b], "session": {"s": 1}, "semester_id": "2026/09"}
            checkin_targets.append(kw.get("target_setting_id"))
            return {"status": "signed_in", "course": cls_b, "classes": [cls_a, cls_b], "session": {"s": 1}, "semester_id": "2026/09"}

        def fake_ap_match(room, sync_enabled=True):
            # Initially stuck on A1#110 AP -> A2#205 reports different_ap until refresh locks onto B
            if any(c.get("force_refresh") for c in wifi_calls) and room == "A2#205":
                return {"status": "matched", "bssid": "bb:bb:bb:bb:bb:02", "known_bssids": bssids_by_room[room]}
            return {"status": "different_ap", "bssid": "aa:aa:aa:aa:aa:01", "known_bssids": bssids_by_room.get(room, [])}

        with (
            mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-24", "14:54", 2026, 12)),
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin),
            mock.patch.object(app_mod, "check_room_ap_match", side_effect=fake_ap_match),
            mock.patch.object(app_mod, "get_known_room_bssids", side_effect=lambda r, **_kw: list(bssids_by_room.get(r, []))),
            mock.patch.object(
                app_mod,
                "rank_rooms_by_ap_signal",
                return_value={"status": "ranked", "best_room": "A2#205", "best_dbm": -48.0, "best_bssid": "bb:bb:bb:bb:bb:02", "ranked_rooms": ["A2#205", "A1#110"], "scores": {"A2#205": -48.0, "A1#110": -78.0}},
            ),
            mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
            mock.patch.object(app_mod, "save_last_wifi_user"),
        ):
            out, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                no_wifi_switch=False,
                do_refresh=True,
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                on_detail=details.append,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out["status"], "signed_in")
        self.assertEqual(checkin_targets, ["sid_B"])
        refresh_calls = [c for c in wifi_calls if c.get("force_refresh")]
        self.assertEqual(len(refresh_calls), 1)
        self.assertEqual(refresh_calls[0]["target_bssids"], ["bb:bb:bb:bb:bb:02"])
        self.assertTrue(any("A2#205" in d and "-48 dBm" in d for d in details))

        # 3. Both open rooms mapped, neither visible (dorm) -> skips all 3 Wi-Fi power-cycles and fails fast
        wifi_calls_dorm = []

        def fake_wifi_dorm(**kw):
            wifi_calls_dorm.append(dict(kw))
            return {"ssid": "Student-5G", "on_campus": True, "already_on_campus": True, "switched": False, "refreshed": False}

        def fake_checkin_fail(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": [cls_a, cls_b], "session": {"s": 1}, "semester_id": "2026/09"}
            return {"status": "failed", "message": "Not in class", "classes": [cls_a, cls_b], "session": {"s": 1}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-24", "14:54", 2026, 12)),
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi_dorm),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_fail),
            mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "different_ap", "bssid": "99:88:77:66:55:44", "known_bssids": []}),
            mock.patch.object(app_mod, "get_known_room_bssids", side_effect=lambda r, **_kw: list(bssids_by_room.get(r, []))),
            mock.patch.object(
                app_mod,
                "rank_rooms_by_ap_signal",
                return_value={"status": "none_visible", "best_room": "", "best_dbm": None, "best_bssid": "", "ranked_rooms": [], "scores": {}},
            ),
            mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
            mock.patch.object(app_mod, "save_last_wifi_user"),
        ):
            out_dorm, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                no_wifi_switch=False,
                do_refresh=True,
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out_dorm["status"], "failed")
        self.assertIn("not in Wi-Fi range", out_dorm["message"])
        self.assertEqual([c for c in wifi_calls_dorm if c.get("force_refresh")], [])

        # 4. Explicit manual target_setting_id='sid_A' overrides signal ranking (never calls rank_rooms_by_ap_signal)
        rank_spy = mock.Mock()
        manual_targets = []

        def fake_checkin_manual(**kw):
            if kw.get("status_only"):
                return {"status": "status_only", "classes": [cls_a, cls_b], "session": {"s": 1}, "semester_id": "2026/09"}
            manual_targets.append(kw.get("target_setting_id"))
            return {"status": "signed_in", "course": cls_a, "classes": [cls_a, cls_b], "session": {"s": 1}, "semester_id": "2026/09"}

        with (
            mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-24", "14:54", 2026, 12)),
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=fake_wifi_dorm),
            mock.patch.object(app_mod, "run_attendance_checkin", side_effect=fake_checkin_manual),
            mock.patch.object(app_mod, "check_room_ap_match", return_value={"status": "matched", "bssid": "aa:aa:aa:aa:aa:01", "known_bssids": ["aa:aa:aa:aa:aa:01"]}),
            mock.patch.object(app_mod, "rank_rooms_by_ap_signal", rank_spy),
            mock.patch.object(app_mod, "load_last_wifi_user", return_value="CST2309001"),
            mock.patch.object(app_mod, "save_last_wifi_user"),
        ):
            out_man, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                no_wifi_switch=False,
                do_refresh=True,
                target_setting_id="sid_A",
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out_man["status"], "signed_in")
        self.assertEqual(manual_targets, ["sid_A"])
        rank_spy.assert_not_called()

    def test_desktop_html_v2_features_present(self):
        root = Path(__file__).resolve().parent.parent
        html_src = (root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        for token in (
            'data-day="week"',
            'data-day="stats"',
            'id="reminders-switch"',
            "week-grid",
            "whatif-simulator",
            "btn-sim-minus",
            "btn-sim-plus",
            "computeSimResult",
            "renderCourseDetail",
            "load_week",
            "step_week",
            "class_reminders",
        ):
            self.assertIn(token, html_src)

    def test_exact_api_attendance_status_closed_ended_and_no_false_signin(self):
        import argparse
        import datetime as _dt
        import importlib.util
        import shutil
        import subprocess
        import tempfile
        import time as _time
        from xmum_attendance import app as app_mod
        from xmum_attendance import autorunner as ar_mod
        from xmum_attendance import client as client_mod
        from xmum_attendance import credentials as creds_mod
        from xmum_attendance import desktop_bridge as bridge_mod
        from xmum_attendance import notifier as notif_mod

        # 1. _normalize_class_record preserves exact XMUM API status fields
        norm = client_mod._normalize_class_record(
            {
                "arrangeDate": "2026-12-30",
                "courseCode": "MAT203",
                "courseName": "Statistics",
                "roomName": "A4#G10",
                "startClassTime": "14:00",
                "endClassTime": "16:00",
                "settingId": "sid_1",
                "attendanceStatus": "0",
                "studentCourseSign": "2",
                "backGroundColor": "1",
                "studentOtherStatus": "3",
                "notEnrolled": True,
                "attendanceMethod": "2",
                "attendanceStatusName": "Absent",
            }
        )
        self.assertEqual(norm["backGroundColor"], "1")
        self.assertEqual(norm["studentOtherStatus"], "3")
        self.assertTrue(norm["notEnrolled"])
        self.assertEqual(norm["attendanceMethod"], "2")
        self.assertEqual(norm["attendanceStatusName"], "Absent")

        # 2. Exact API open/closed/ended/leave/N/A detection (0-min grace + backGroundColor + empty status guard)
        now_1420 = _dt.datetime(2026, 12, 30, 14, 20, tzinfo=_dt.timezone(_dt.timedelta(hours=8)))
        now_1501 = _dt.datetime(2026, 12, 30, 15, 1, tzinfo=_dt.timezone(_dt.timedelta(hours=8)))

        base_ongoing = {
            "arrangeDate": "2026-12-30",
            "courseCode": "MAT203",
            "courseName": "Statistics",
            "roomName": "A4#G10",
            "roomNumber": "140",
            "startClassTime": "14:00",
            "endClassTime": "16:00",
            "settingId": "sid_1",
            "attendanceStatus": "0",
            "studentCourseSign": "1",
            "backGroundColor": "1",
        }
        closed_midclass = dict(base_ongoing, studentCourseSign="2")
        ended_by_bg = dict(base_ongoing, backGroundColor="2")
        ended_by_1m_past = dict(base_ongoing, startClassTime="13:00", endClassTime="15:00", backGroundColor="1")
        not_started_with_sid = dict(base_ongoing, attendanceStatus="", signInStatus="")
        on_leave_cls = dict(base_ongoing, studentOtherStatus="3")
        not_enrolled_cls = dict(base_ongoing, notEnrolled=True)
        suspended_cls = dict(base_ongoing, studentOtherStatus="5")
        ended_no_att = dict(base_ongoing, settingId=None, attendanceStatus="", studentCourseSign="0", backGroundColor="2")

        self.assertTrue(client_mod.is_open_for_student(base_ongoing, now=now_1420))
        self.assertFalse(client_mod.is_open_for_student(closed_midclass, now=now_1420))
        self.assertTrue(client_mod.is_attendance_closed(closed_midclass))
        self.assertFalse(client_mod.is_class_time_ended(closed_midclass, now=now_1420))

        # backGroundColor == "2" ends class even before clock passes endClassTime
        self.assertTrue(client_mod.is_class_time_ended(ended_by_bg, now=now_1420))
        self.assertTrue(client_mod.is_class_ended(ended_by_bg, now=now_1420))
        self.assertFalse(client_mod.is_open_for_student(ended_by_bg, now=now_1420))

        # 15:01 is past 15:00 endClassTime (0-min grace, matching XMUM official portal)
        self.assertTrue(client_mod.is_class_time_ended(ended_by_1m_past, now=now_1501))
        self.assertFalse(client_mod.is_open_for_student(ended_by_1m_past, now=now_1501))

        # Empty attendanceStatus with portal metadata means "not started yet"
        self.assertFalse(client_mod.is_open_for_student(not_started_with_sid, now=now_1420))

        # On Leave / notEnrolled / suspended are never open
        self.assertTrue(client_mod.is_on_leave(on_leave_cls))
        self.assertFalse(client_mod.is_open_for_student(on_leave_cls, now=now_1420))
        self.assertTrue(client_mod.is_not_applicable(not_enrolled_cls))
        self.assertFalse(client_mod.is_open_for_student(not_enrolled_cls, now=now_1420))
        self.assertTrue(client_mod.is_not_applicable(suspended_cls))
        self.assertFalse(client_mod.is_open_for_student(suspended_cls, now=now_1420))

        # Exact user-facing badges & Today status summaries
        self.assertEqual(
            client_mod.classify_class_badge(closed_midclass, 0, today_iso="2026-12-30", now_hhmm="14:20"),
            ("Closed", "danger", False),
        )
        self.assertEqual(
            client_mod.classify_class_badge(ended_by_bg, 0, today_iso="2026-12-30", now_hhmm="14:20"),
            ("Absent", "danger", False),
        )
        self.assertEqual(
            client_mod.classify_class_badge(ended_no_att, 0, today_iso="2026-12-30", now_hhmm="14:20"),
            ("Ended", "neutral", False),
        )
        self.assertEqual(
            client_mod.classify_class_badge(on_leave_cls, 0, today_iso="2026-12-30", now_hhmm="14:20"),
            ("On Leave", "info", False),
        )
        self.assertEqual(
            client_mod.classify_class_badge(not_enrolled_cls, 0, today_iso="2026-12-30", now_hhmm="14:20"),
            ("N/A", "neutral", False),
        )
        self.assertEqual(
            client_mod.classify_class_badge(not_started_with_sid, 0, today_iso="2026-12-30", now_hhmm="14:20"),
            ("Not Open", "neutral", False),
        )
        self.assertEqual(
            client_mod.summarize_today_status([closed_midclass], now=now_1420),
            "Attendance closed",
        )
        self.assertEqual(
            client_mod.summarize_today_status([ended_by_1m_past], now=now_1501),
            "Attendance ended",
        )
        self.assertEqual(
            client_mod.summarize_today_status([ended_no_att], now=now_1501),
            "All classes ended",
        )
        self.assertEqual(
            client_mod.summarize_today_status([not_started_with_sid], now=now_1420),
            "Attendance not open yet",
        )

        # 3. Closed/ended submit error classifier (never confuses PIN errors)
        self.assertTrue(client_mod.is_closed_or_ended_error("Attendance has ended"))
        self.assertTrue(client_mod.is_closed_or_ended_error("考勤已结束，无法签到"))
        self.assertTrue(client_mod.is_closed_or_ended_error("Attendance has not started yet."))
        self.assertFalse(client_mod.is_closed_or_ended_error("Invalid PIN code"))
        self.assertFalse(client_mod.is_closed_or_ended_error("签到码错误"))

        # 4. run_attendance_checkin: if class closes between prefetch and submit, returns none_open (not failed)
        sess_fake = {"transport": object(), "auth_token": "tok", "extra_headers": {}}
        with mock.patch.object(
            client_mod,
            "acad_request",
            side_effect=lambda _s, path, method="POST", body=None: (
                {"meta": {"success": False, "message": "考勤已结束"}, "data": False}
                if "updateStuAttendance" in path
                else {"meta": {"success": True, "statusCode": 200}, "data": {"records": [closed_midclass]}}
            ),
        ):
            res_closed = client_mod.run_attendance_checkin(
                "CST2309001",
                "pw",
                date_iso="2026-12-30",
                session=sess_fake,
                semester_id="2026/09",
                prefetched={"date_iso": "2026-12-30", "semester_id": "2026/09", "classes": [base_ongoing], "session": sess_fake},
                now=now_1420,
            )
        self.assertEqual(res_closed["status"], "none_open")
        self.assertEqual(res_closed["classes"][0]["studentCourseSign"], "2")

        # 5. _run_checkin_with_ap_refresh: 0 open classes skips "Signing in..." and Wi-Fi refresh; closed error aborts retries
        statuses_seen = []
        wifi_calls = []
        with (
            mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-30", "14:20", 2026, 12)),
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=lambda **kw: (wifi_calls.append(kw) or {"already_on_campus": True, "on_campus": True, "ssid": "Student-5G"})),
            mock.patch.object(
                app_mod,
                "_checkin_with_retry",
                side_effect=lambda **kw: (
                    {"status": "status_only", "date_iso": "2026-12-30", "semester_id": "2026/09", "classes": [closed_midclass], "session": sess_fake}
                    if kw.get("status_only")
                    else {"status": "none_open", "date_iso": "2026-12-30", "semester_id": "2026/09", "classes": [closed_midclass], "session": sess_fake}
                ),
            ),
            mock.patch.object(app_mod, "check_room_ap_match", side_effect=AssertionError("AP check must not run when 0 classes open")),
        ):
            out_idle, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                do_refresh=True,
                on_status=lambda m: statuses_seen.append(m),
                retry_pause_sec=0.0,
            )
        self.assertEqual(out_idle["status"], "none_open")
        self.assertFalse(any("Signing in" in s for s in statuses_seen), f"Unexpected signing-in status: {statuses_seen}")
        self.assertEqual(len([w for w in wifi_calls if w.get("force_refresh")]), 0)

        wifi_closed_calls = []
        with (
            mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-30", "14:20", 2026, 12)),
            mock.patch.object(app_mod, "ensure_campus_wifi", side_effect=lambda **kw: (wifi_closed_calls.append(kw) or {"already_on_campus": True, "on_campus": True, "ssid": "Student-5G"})),
            mock.patch.object(
                app_mod,
                "_checkin_with_retry",
                side_effect=lambda **kw: (
                    {"status": "status_only", "date_iso": "2026-12-30", "semester_id": "2026/09", "classes": [base_ongoing], "session": sess_fake}
                    if kw.get("status_only")
                    else {"status": "failed", "message": "Attendance has ended", "closed": True, "classes": [base_ongoing], "session": sess_fake}
                ),
            ),
            mock.patch.object(app_mod, "should_skip_wifi_refresh", return_value=(True, "ok")),
        ):
            out_closed_err, _ = app_mod._run_checkin_with_ap_refresh(
                "CST2309001",
                "pw",
                do_refresh=True,
                max_refresh_attempts=3,
                retry_pause_sec=0.0,
                sleep_fn=lambda _s: None,
            )
        self.assertEqual(out_closed_err["status"], "failed")
        self.assertEqual(len([w for w in wifi_closed_calls if w.get("force_refresh")]), 0)

        # 6. credentials, autorunner, notifier & DesktopController respect new status fields
        san = creds_mod._sanitize_cached_class(norm)
        for k in ("backGroundColor", "studentOtherStatus", "notEnrolled", "attendanceMethod", "attendanceStatusName"):
            self.assertIn(k, san)
        self.assertEqual(ar_mod.pending_classes([on_leave_cls, not_enrolled_cls, closed_midclass], 14 * 60 + 20, today_iso="2026-12-30", now_hhmm="14:20"), [])
        delay_lv, nxt_lv = notif_mod.compute_next_poll_delay([on_leave_cls, not_enrolled_cls], "14:20", today_iso="2026-12-30", active_interval=8.0, day_done_interval=10800.0)
        self.assertGreater(delay_lv, 8.0)
        self.assertIsNone(nxt_lv)

        args = argparse.Namespace(reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=True, status=False, code="", ap_hud=False)
        with mock.patch("xmum_attendance.client.get_kl_now", return_value=("2026-12-30", "14:20", 2026, 12)):
            ctrl = bridge_mod.DesktopController(
                args,
                checkin_runner=lambda *a, **kw: ({"status": "none_open", "date_iso": "2026-12-30", "semester_id": "2026/09", "classes": [closed_midclass], "session": sess_fake}, {}),
                load_creds_fn=lambda: ("CST2309001", "pw"),
                list_accounts_fn=lambda: ["CST2309001"],
                load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
                save_prefs_fn=lambda _p: None,
                enable_background_threads=False,
            )
            ctrl.start()
            deadline = _time.time() + 3.0
            while _time.time() < deadline and ctrl.get_state()["view"].get("screen") != "today":
                _time.sleep(0.02)
            v = ctrl.get_state()["view"]
            self.assertEqual(v["screen"], "today")
            self.assertEqual(v["headline"], "Attendance closed")
            self.assertEqual(v["classes"][0]["badge"], "Closed")
            self.assertFalse(v["classes"][0]["canCheckin"])
            ctrl.shutdown()

        # 7. Android Termux parity
        root = Path(__file__).resolve().parent.parent
        t_spec = importlib.util.spec_from_file_location("xmum_termux_status", root / "mobile" / "android" / "android_checkin.py")
        t_mod = importlib.util.module_from_spec(t_spec)
        t_spec.loader.exec_module(t_mod)
        self.assertTrue(t_mod._is_class_ended(ended_by_bg, today_iso="2026-12-30", now_hhmm="14:20"))
        self.assertTrue(t_mod._is_class_ended(ended_by_1m_past, today_iso="2026-12-30", now_hhmm="15:01"))
        self.assertFalse(t_mod._is_open_for_student(closed_midclass, today_iso="2026-12-30", now_hhmm="14:20"))
        self.assertFalse(t_mod._is_open_for_student(on_leave_cls, today_iso="2026-12-30", now_hhmm="14:20"))
        self.assertFalse(t_mod._is_open_for_student(not_enrolled_cls, today_iso="2026-12-30", now_hhmm="14:20"))
        self.assertFalse(t_mod._is_open_for_student(not_started_with_sid, today_iso="2026-12-30", now_hhmm="14:20"))
        self.assertTrue(t_mod._is_closed_or_ended_error("考勤已结束"))
        self.assertFalse(t_mod._is_closed_or_ended_error("Invalid PIN code"))
        self.assertEqual(t_mod._summarize_today_status([closed_midclass], today_iso="2026-12-30", now_hhmm="14:20"), "Attendance closed")
        self.assertEqual(t_mod._summarize_today_status([ended_by_1m_past], today_iso="2026-12-30", now_hhmm="15:01"), "Attendance ended")

        # 8. iOS Scriptable parity (exact status + zero REFRESH_WIFI when closed)
        if shutil.which("node"):
            ios_script = root / "mobile" / "ios" / "XMUM-Attendance-Scriptable.js"
            node_status = f"""
const assert = require("assert");
const mod = require({json.dumps(str(ios_script))});
(async () => {{
  const now1420 = {{ dateISO: "2026-12-30", timeHHMM: "14:20" }};
  const now1501 = {{ dateISO: "2026-12-30", timeHHMM: "15:01" }};
  const base = {{
    arrangeDate: "2026-12-30", courseCode: "MAT203", courseName: "Stats", roomName: "A4#G10",
    startClassTime: "14:00", endClassTime: "16:00", settingId: "sid_1",
    attendanceStatus: "0", studentCourseSign: "1", backGroundColor: "1",
  }};
  const closedMid = {{ ...base, studentCourseSign: "2" }};
  const endedBg = {{ ...base, backGroundColor: "2" }};
  const ended1m = {{ ...base, startClassTime: "13:00", endClassTime: "15:00" }};
  const notStarted = {{ ...base, attendanceStatus: "", signInStatus: "" }};
  const onLeave = {{ ...base, studentOtherStatus: "3" }};
  const notEnrolled = {{ ...base, notEnrolled: true }};

  assert.strictEqual(mod.isOpenForStudent(base, now1420), true);
  assert.strictEqual(mod.isOpenForStudent(closedMid, now1420), false);
  assert.strictEqual(mod.isOpenForStudent(endedBg, now1420), false);
  assert.strictEqual(mod.isOpenForStudent(ended1m, now1501), false);
  assert.strictEqual(mod.isOpenForStudent(notStarted, now1420), false);
  assert.strictEqual(mod.isOpenForStudent(onLeave, now1420), false);
  assert.strictEqual(mod.isOpenForStudent(notEnrolled, now1420), false);

  assert.strictEqual(mod.classifyClassBadge(closedMid, 0, now1420).label, "Closed");
  assert.strictEqual(mod.classifyClassBadge(endedBg, 0, now1420).label, "Absent");
  assert.strictEqual(mod.classifyClassBadge(onLeave, 0, now1420).label, "On Leave");
  assert.strictEqual(mod.classifyClassBadge(notEnrolled, 0, now1420).label, "N/A");
  assert.strictEqual(mod.summarizeTodayStatus([closedMid], now1420), "Attendance closed");
  assert.strictEqual(mod.summarizeTodayStatus([ended1m], now1501), "Attendance ended");
  assert.strictEqual(mod.isClosedOrEndedError("考勤已结束"), true);
  assert.strictEqual(mod.isClosedOrEndedError("Invalid PIN code"), false);

  // Smart mode: when class closes between fetch and submit, must return no_open_class (NOT REFRESH_WIFI!)
  let calls = 0;
  const rClosed = await mod.executeAttendanceFlow(
    mod.parseShortcutParam({{ mode: "smart", attempt: 1, maxAttempts: 3, ssid: "Student-5G", bssid: "aa:bb:cc:dd:ee:02", rssi: -55 }}),
    {{
      creds: {{ username: "CST2309001", password: "pw" }},
      interactive: false,
      loginCas: async () => ({{ authToken: "t", cookieMap: new Map(), extraHeaders: {{}} }}),
      fetchSemester: async () => "2026/09",
      fetchClasses: async () => (++calls === 1 ? [base] : [closedMid]),
      submitAttendance: async () => ({{ meta: {{ success: false, message: "Attendance has ended" }}, data: false }}),
      notify: async () => {{}},
      setShortcutOutput: () => {{}},
      loadCache: () => ({{ "A4#G10": [{{ bssid: "aa:bb:cc:dd:ee:02" }}] }}),
      saveCache: () => {{}},
      fetchRoomAps: async () => [],
      postRoomAp: async () => ({{ ok: true }}),
      nowDate: () => new Date("2026-12-30T06:20:00Z"),
      sleepFn: async () => {{}},
    }}
  );
  assert.strictEqual(rClosed.outcome, "no_open_class");
  assert.ok(rClosed.output.includes("Attendance closed"), rClosed.output);
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            proc_s = subprocess.run(["node", "-e", node_status], capture_output=True, text=True, check=False)
            self.assertEqual(proc_s.returncode, 0, f"iOS status node test failed:\n{proc_s.stderr}\n{proc_s.stdout}")

    def test_background_srun_captive_portal_auto_login_and_redacted_ssid(self):
        from unittest import mock
        from xmum_attendance.desktop_bridge import DesktopController
        from xmum_attendance.room_ap import (
            MacOSWifiObserver,
            parse_macos_wifi_summary,
            parse_windows_wifi_interface,
        )
        import xmum_attendance.wifi as wifi_mod

        # 1. Security field parsing (macOS ipconfig getsummary + Windows netsh) & CaptiveNetwork SCDynamicStore pattern
        mac_open = parse_macos_wifi_summary("  BSSID : <redacted>\n  SSID : <redacted>\n  Security : NONE\n")
        self.assertEqual(mac_open["security"], "NONE")
        self.assertTrue(mac_open["redacted"])
        mac_ent = parse_macos_wifi_summary("  BSSID : <redacted>\n  SSID : <redacted>\n  Security : WPA2_ENTERPRISE\n")
        self.assertEqual(mac_ent["security"], "WPA2_ENTERPRISE")
        win_open = parse_windows_wifi_interface("    SSID : Student\n    Authentication : Open\n    Signal : 80%\n")
        self.assertEqual(win_open["security"], "NONE")
        self.assertIn(b"State:/Network/Interface/.*/CaptiveNetwork", MacOSWifiObserver._PATTERNS)
        self.assertIn(b"State:/Network/Interface/.*/IPv4", MacOSWifiObserver._PATTERNS)

        # 2. detect_open_campus_wifi & detect_current_campus_ssid handle redacted macOS SSID safely
        ok_redacted, ssid_redacted, ip_redacted = wifi_mod.detect_open_campus_wifi(
            {"ssid": "", "bssid": "", "security": "NONE", "redacted": True},
            platform="darwin",
            lookup_fn=lambda _h: "10.68.102.2",
            iface_ip="10.72.199.220",
        )
        self.assertTrue(ok_redacted)
        self.assertEqual(ssid_redacted, "Student")
        self.assertEqual(ip_redacted, "10.72.199.220")
        self.assertEqual(
            wifi_mod.detect_current_campus_ssid(
                platform="darwin",
                lookup_fn=lambda _h: "10.68.102.2",
                wifi_info={"ssid": "", "security": "NONE", "redacted": True},
                iface_ip="10.72.199.220",
            ),
            "Student",
        )

        # Enterprise (Student-5G) with redacted SSID must NOT be misclassified as open Student
        ok_ent, _, _ = wifi_mod.detect_open_campus_wifi(
            {"ssid": "", "bssid": "", "security": "ENTERPRISE", "redacted": True},
            platform="darwin",
            lookup_fn=lambda _h: "10.68.102.2",
            iface_ip="10.72.199.220",
        )
        self.assertFalse(ok_ent)

        # Open cafe/airport Wi-Fi with non-campus IP or non-campus DNS must NOT trigger Srun
        ok_cafe, _, _ = wifi_mod.detect_open_campus_wifi(
            {"ssid": "", "bssid": "", "security": "NONE", "redacted": True},
            platform="darwin",
            lookup_fn=lambda _h: "203.0.113.5",
            iface_ip="192.168.1.25",
        )
        self.assertFalse(ok_cafe)

        # Before DHCP assigns a 10.x IP (empty or APIPA), do not fire premature Srun calls
        ok_nodhcp, _, _ = wifi_mod.detect_open_campus_wifi(
            {"ssid": "", "bssid": "", "security": "NONE", "redacted": True},
            platform="darwin",
            lookup_fn=lambda _h: "10.68.102.2",
            iface_ip="169.254.12.34",
        )
        self.assertFalse(ok_nodhcp)

        # Windows unredacted 'Student' with campus DNS resolves cleanly
        ok_win, ssid_win, _ = wifi_mod.detect_open_campus_wifi(
            {"ssid": "Student", "bssid": "aa:bb:cc:dd:ee:01", "security": "NONE"},
            platform="win32",
            lookup_fn=lambda _h: "10.68.102.2",
            iface_ip="",
        )
        self.assertTrue(ok_win)
        self.assertEqual(ssid_win, "Student")

        # 3. ensure_campus_wifi(defer_srun=False) runs Srun when macOS redacts SSID on open Student Wi-Fi
        srun_fallback_hits = []
        with (
            mock.patch.object(
                wifi_mod,
                "detect_current_campus_ssid",
                return_value="Student",
            ),
            mock.patch.object(wifi_mod, "_get_macos_wifi_dev", return_value="en0"),
            mock.patch.object(wifi_mod, "_macos_iface_ip_fast", return_value="10.72.199.220"),
        ):
            res_w = wifi_mod.ensure_campus_wifi(
                lookup_fn=lambda _h: "10.68.102.2",
                platform="darwin",
                wifi_username="DSC2502221",
                wifi_password="pw",
                srun_login_fn=lambda u, p, **kw: (
                    srun_fallback_hits.append((u, kw.get("ip")))
                    or {"ok": True, "srun_authenticated": True, "ip": kw.get("ip") or "10.72.199.220"}
                ),
                defer_srun=False,
            )
        self.assertTrue(res_w["on_campus"])
        self.assertTrue(res_w.get("srun_authenticated"))
        self.assertEqual(res_w.get("ssid"), "Student")
        self.assertEqual(srun_fallback_hits, [("DSC2502221", "10.72.199.220")])

        # 4. DesktopController wakes on OS Wi-Fi/CaptiveNetwork event EVEN WHEN WINDOW IS HIDDEN and signs in to Srun
        obs_holder = []
        srun_events = []
        srun_done_evt = threading.Event()
        notifications = []

        class _FakeCaptiveObserver:
            def __init__(self, on_change):
                self.on_change = on_change
                self.stopped = False
                obs_holder.append(self)

            def start(self):
                return True

            def stop(self):
                self.stopped = True

        def fake_srun(u, p, **kw):
            srun_events.append((u, p, kw.get("ip")))
            srun_done_evt.set()
            return {"ok": True, "srun_authenticated": True, "ip": kw.get("ip") or "10.72.199.220"}

        args = argparse.Namespace(
            reset=False, no_ap_sync=True, no_wifi_refresh=True, no_wifi_switch=False, status=True, code="", ap_hud=False
        )
        ctrl = DesktopController(
            args,
            load_creds_fn=lambda: ("DSC2502221", "pw"),
            list_accounts_fn=lambda: ["DSC2502221"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            wifi_info_fn=lambda: {"ssid": "", "bssid": "", "security": "NONE", "redacted": True},
            wifi_observer_cls=_FakeCaptiveObserver,
            srun_login_fn=fake_srun,
            detect_open_wifi_fn=lambda info: (
                (True, "Student", "10.72.199.220")
                if (info or {}).get("security") == "NONE"
                else (False, "", "")
            ),
            srun_cooldown_sec=0.05,
            notify_fn=lambda t, m: notifications.append((t, m)),
            enable_background_threads=False,
        )
        # Hide/minimize the window BEFORE loop starts — must remain idle until OS Wi-Fi event arrives
        ctrl.handle_action({"action": "set_visibility", "visible": False})
        t_bg = threading.Thread(target=ctrl._wifi_chip_loop, daemon=True)
        t_bg.start()
        try:
            deadline = time.time() + 1.0
            while not obs_holder and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(obs_holder), 1)
            # Zero polling while hidden with no OS event
            self.assertFalse(srun_done_evt.wait(timeout=0.12))
            self.assertEqual(srun_events, [])

            # OS fires Wi-Fi / CaptiveNetwork event while hidden -> wakes immediately & signs in to Srun!
            obs_holder[0].on_change()
            self.assertTrue(srun_done_evt.wait(timeout=1.5))
            self.assertEqual(srun_events, [("DSC2502221", "pw", "10.72.199.220")])
            self.assertEqual(ctrl.get_state()["wifiChip"]["state"], "campus")
            self.assertEqual(ctrl.get_state()["wifiChip"]["label"], "Student")
            self.assertEqual(len(notifications), 1)
            self.assertIn("Student", notifications[0][1])
        finally:
            ctrl.shutdown()
            t_bg.join(timeout=1.5)
        self.assertTrue(obs_holder[0].stopped)

        # 5. Auth failure suppresses repeated Srun attempts for the same bad password, and account reset clears it
        bad_calls = []
        creds_box = {"u": "DSC2502221", "p": "wrong"}
        ctrl_auth = DesktopController(
            args,
            load_creds_fn=lambda: (creds_box["u"], creds_box["p"]),
            list_accounts_fn=lambda: [creds_box["u"]],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            srun_login_fn=lambda u, p, **kw: (
                bad_calls.append((u, p))
                or ({"ok": False, "auth_failed": True, "error": "Password error"} if p == "wrong" else {"ok": True, "srun_authenticated": True, "ip": "10.72.199.220"})
            ),
            detect_open_wifi_fn=lambda _info: (True, "Student", "10.72.199.220"),
            srun_cooldown_sec=0.0,
            notify_fn=lambda _t, _m: None,
            enable_background_threads=False,
        )
        ctrl_auth._try_auto_srun_login({"ssid": "Student"}, from_os_event=True, force_check=True)
        ctrl_auth._try_auto_srun_login({"ssid": "Student"}, from_os_event=True, force_check=True)
        self.assertEqual(len(bad_calls), 1, "must not spam Srun after auth_failed for same credentials")

        # Updating password resets suppression and authenticates cleanly
        creds_box["p"] = "correct"
        with ctrl_auth._cond:
            ctrl_auth._reset_account_session_locked()
        res_ok = ctrl_auth._try_auto_srun_login({"ssid": "Student"}, from_os_event=True, force_check=True)
        self.assertTrue(res_ok and res_ok.get("ok"))
        self.assertEqual(len(bad_calls), 2)

        # 6. Optional separate Campus Wi-Fi password: encrypted local storage, fallback to CAS, and DesktopController flow
        import xmum_attendance.credentials as creds_mod
        import xmum_attendance.app as app_mod

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".xmum.env"
            creds_mod.save_credentials("DSC2502221", "cas-pw-1", platform="linux", posix_path=env_file, use_keychain=False)
            self.assertEqual(
                creds_mod.load_wifi_password("DSC2502221", "cas-pw-1", platform="linux", posix_path=env_file, use_keychain=False, env={}),
                "cas-pw-1",
            )
            self.assertFalse(creds_mod.has_custom_wifi_password("DSC2502221", platform="linux", posix_path=env_file, use_keychain=False, env={}))

            self.assertTrue(
                creds_mod.save_wifi_password("DSC2502221", "wifi-ldap-pw!", platform="linux", posix_path=env_file, use_keychain=False)
            )
            self.assertTrue(creds_mod.has_custom_wifi_password("DSC2502221", platform="linux", posix_path=env_file, use_keychain=False, env={}))
            self.assertEqual(
                creds_mod.load_wifi_password("DSC2502221", "cas-pw-1", platform="linux", posix_path=env_file, use_keychain=False, env={}),
                "wifi-ldap-pw!",
            )
            # Updating CAS password preserves custom Wi-Fi password
            creds_mod.save_credentials("DSC2502221", "cas-pw-2", platform="linux", posix_path=env_file, use_keychain=False)
            self.assertEqual(
                creds_mod.load_wifi_password("DSC2502221", "cas-pw-2", platform="linux", posix_path=env_file, use_keychain=False, env={}),
                "wifi-ldap-pw!",
            )
            # Clearing custom Wi-Fi password falls back to CAS password
            creds_mod.save_wifi_password("DSC2502221", "", platform="linux", posix_path=env_file, use_keychain=False)
            self.assertFalse(creds_mod.has_custom_wifi_password("DSC2502221", platform="linux", posix_path=env_file, use_keychain=False, env={}))
            self.assertEqual(
                creds_mod.load_wifi_password("DSC2502221", "cas-pw-2", platform="linux", posix_path=env_file, use_keychain=False, env={}),
                "cas-pw-2",
            )

        # macOS machine-bound file secret store round-trip for separate Wi-Fi password
        if sys.platform == "darwin":
            with tempfile.TemporaryDirectory() as tmp:
                sec_file = Path(tmp) / "secrets.json"
                acct_file = Path(tmp) / "accounts.json"
                env_patch = {"XMUM_FILE_SECRETS": "1", "XMUM_SECRET_STORE_PATH": str(sec_file)}
                with mock.patch.dict(os.environ, env_patch, clear=False):
                    creds_mod.clear_keychain_mem_cache()
                    creds_mod.save_credentials("DSC2502221", "cas-mac-pw", platform="darwin", accounts_path=acct_file, use_keychain=True)
                    creds_mod.save_wifi_password("DSC2502221", "wifi-mac-pw", platform="darwin", use_keychain=True)
                    self.assertNotIn("wifi-mac-pw", sec_file.read_text(encoding="utf-8"))
                    creds_mod.clear_keychain_mem_cache()
                    self.assertEqual(
                        creds_mod.load_wifi_password("DSC2502221", "cas-mac-pw", platform="darwin", use_keychain=True, env={}),
                        "wifi-mac-pw",
                    )
                    creds_mod.remove_saved_account("DSC2502221", platform="darwin", accounts_path=acct_file, use_keychain=True)
                    self.assertFalse(creds_mod.has_custom_wifi_password("DSC2502221", platform="darwin", use_keychain=True, env={}))
                    creds_mod.clear_keychain_mem_cache()

        # DesktopController: Srun E2901 sets wifiAuthNeeded=True -> save_wifi_password clears flag & signs in immediately
        wifi_store = {}
        srun_pw_seen = []

        def fake_srun_separate(u, pw, **kw):
            srun_pw_seen.append((u, pw))
            if pw == "wifi-real-pw":
                return {"ok": True, "srun_authenticated": True, "ip": "10.72.199.220"}
            return {"ok": False, "auth_failed": True, "error": "E2901: (Third party 1)LDAP password verification error."}

        ctrl_sep = DesktopController(
            args,
            load_creds_fn=lambda: ("DSC2502221", "cas-only-pw"),
            save_creds_fn=lambda u, p: None,
            load_wifi_pw_fn=lambda u, cas_p="": wifi_store.get(u, cas_p),
            save_wifi_pw_fn=lambda u, wp: (wifi_store.__setitem__(u, wp) if wp else wifi_store.pop(u, None)),
            has_wifi_pw_fn=lambda u: bool(wifi_store.get(u)),
            list_accounts_fn=lambda: ["DSC2502221"],
            load_prefs_fn=lambda: {"refresh_wifi": True, "auto_checkin_ap": False},
            save_prefs_fn=lambda _p: None,
            srun_login_fn=fake_srun_separate,
            detect_open_wifi_fn=lambda _info: (True, "Student", "10.72.199.220"),
            srun_cooldown_sec=0.0,
            notify_fn=lambda _t, _m: None,
            enable_background_threads=False,
        )
        ctrl_sep._try_auto_srun_login({"ssid": "Student"}, from_os_event=True, force_check=True)
        st_need = ctrl_sep.get_state()
        self.assertTrue(st_need["wifiAuthNeeded"])
        self.assertFalse(st_need["hasWifiPassword"])
        self.assertNotIn("cas-only-pw", json.dumps(st_need))

        # Saving custom Wi-Fi password clears wifiAuthNeeded and immediately authenticates Srun
        res_save_wp = ctrl_sep.handle_action({"action": "save_wifi_password", "username": "DSC2502221", "wifiPassword": "wifi-real-pw"})
        self.assertTrue(res_save_wp["ok"])
        st_ok = ctrl_sep.get_state()
        self.assertFalse(st_ok["wifiAuthNeeded"])
        self.assertTrue(st_ok["hasWifiPassword"])
        self.assertNotIn("wifi-real-pw", json.dumps(st_ok))
        self.assertEqual(srun_pw_seen, [("DSC2502221", "cas-only-pw"), ("DSC2502221", "wifi-real-pw")])

        # app._run_checkin_with_ap_refresh forwards explicit wifi_password to ensure_campus_wifi
        seen_wifi_pws = []
        with (
            mock.patch.object(
                app_mod,
                "ensure_campus_wifi",
                side_effect=lambda **kw: (seen_wifi_pws.append(kw.get("wifi_password")) or {"already_on_campus": True, "on_campus": True, "ssid": "Student"}),
            ),
            mock.patch.object(
                app_mod,
                "run_attendance_checkin",
                return_value={"status": "none_open", "classes": [], "date_iso": "2026-12-31"},
            ),
        ):
            app_mod._run_checkin_with_ap_refresh(
                "DSC2502221", "cas-only-pw", do_refresh=False, wifi_password="wifi-real-pw"
            )
        self.assertEqual(seen_wifi_pws, ["wifi-real-pw"])

        # desktop.html contains optional Wi-Fi password controls & banner
        root = Path(__file__).resolve().parent.parent
        html_src = (root / "xmum_attendance" / "ui_assets" / "desktop.html").read_text(encoding="utf-8")
        for token in ("wifi-pw-form", "login-wifi-pass", "save_wifi_password", "wifi-auth-banner"):
            self.assertIn(token, html_src)


if __name__ == "__main__":
    unittest.main()
