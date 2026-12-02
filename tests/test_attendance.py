"""Comprehensive unit tests for XMUM Attendance (Windows 10/11, macOS, iOS, Android)."""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from server.ap_registry_server import RoomAPStore, create_server
from unittest import mock
from xmum_attendance.app import _checkin_with_retry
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
    is_open_for_student,
    is_signed_in,
    login_cas_http,
    offset_date_iso,
    run_attendance_checkin,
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
                {"refresh_wifi": True, "watch_enabled": True, "sync_room_ap": True},
            )
            save_prefs({"refresh_wifi": False, "watch_enabled": False, "sync_room_ap": False}, prefs_path=pp, platform="darwin")
            self.assertEqual(
                load_prefs(prefs_path=pp, platform="darwin"),
                {"refresh_wifi": False, "watch_enabled": False, "sync_room_ap": False},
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
        d_early, nxt_early = compute_next_poll_delay(schedule, "08:40", active_interval=8.0, idle_interval=300.0)
        self.assertEqual(d_early, 300.0)
        self.assertEqual(nxt_early["courseCode"], "C1")

        d_lead, nxt_lead = compute_next_poll_delay(schedule, "08:50", active_interval=8.0, idle_interval=300.0)
        self.assertEqual(d_lead, 8.0)
        self.assertEqual(nxt_lead["courseCode"], "C1")

        # Once C1 is signed in, 10:45 sleeps ~5m toward 10:50, and 10:50 activates 8s for C2!
        schedule[0]["attendanceStatus"] = "1"
        d_wait_c2, nxt_c2 = compute_next_poll_delay(schedule, "10:47", active_interval=8.0, idle_interval=300.0)
        self.assertEqual(d_wait_c2, 180.0)
        self.assertEqual(nxt_c2["courseCode"], "C2")

        d_lead_c2, nxt_c2_active = compute_next_poll_delay(schedule, "10:50", active_interval=8.0, idle_interval=300.0)
        self.assertEqual(d_lead_c2, 8.0)
        self.assertEqual(nxt_c2_active["courseCode"], "C2")

        schedule[1]["attendanceStatus"] = "1"
        d_done, nxt_done = compute_next_poll_delay(schedule, "11:30", active_interval=8.0, idle_interval=300.0)
        self.assertEqual(d_done, 300.0)
        self.assertIsNone(nxt_done)

        # Background plist, LaunchAgent enable/disable mock, & PID lockfile
        cmd = build_watch_command(executable="/Applications/Attendance.app/Contents/MacOS/Attendance", frozen=True)
        self.assertEqual(Path(cmd[0]).name, "Attendance")
        self.assertEqual(cmd[1], "--watch")
        plist_xml = build_macos_plist(cmd, Path("/tmp/watch.log"))
        self.assertIn("com.xmum.attendance.watch", plist_xml)
        self.assertIn("<string>--watch</string>", plist_xml)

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


if __name__ == "__main__":
    unittest.main()
