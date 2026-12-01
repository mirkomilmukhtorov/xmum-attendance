"""Desktop GUI (Windows 10/11 & macOS) and CLI entrypoints for XMUM Attendance."""
from __future__ import annotations

import argparse
import ctypes
import getpass
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .client import AuthError, is_open_for_student, is_signed_in, run_attendance_checkin
from .credentials import clear_credentials, load_credentials, save_credentials
from .wifi import ensure_campus_wifi


def _resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / rel


def _safe_print(msg: str, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    if stream is not None:
        print(msg, file=stream)


def _format_classes_lines(classes: List[Dict[str, Any]]) -> str:
    if not classes:
        return "No classes scheduled today."
    lines = []
    for c in classes:
        if is_signed_in(c):
            badge = "Signed In"
        elif is_open_for_student(c):
            badge = "OPEN"
        elif str(c.get("attendanceStatus") or "") == "2":
            badge = "N/A"
        else:
            badge = "Not Open"
        title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p)
        room = c.get("roomName") or "Campus"
        lines.append(f"• {c.get('startClassTime')}–{c.get('endClassTime')} | {title} ({room}) — {badge}")
    return "\n".join(lines)


def run_cli(args: argparse.Namespace) -> int:
    if args.reset:
        clear_credentials()

    username, password = load_credentials()
    if not username or not password:
        if not sys.stdin or not sys.stdin.isatty():
            _safe_print("Missing credentials. Run interactively or pass XMUM_USERNAME / XMUM_CAS_PASSWORD.", err=True)
            return 3
        _safe_print("First-time XMUM Attendance setup (saved locally on this device only):")
        username = input("  XMUM Student ID (e.g. DSC2502221): ").strip().upper()
        password = getpass.getpass("  XMUM CAS Password (hidden): ")
        if not username or not password:
            _safe_print("Student ID and password are required.", err=True)
            return 1
        save_credentials(username, password)
        _safe_print("Credentials saved locally.\n")

    if not args.no_wifi_switch and not args.status:
        _safe_print("Checking campus Wi-Fi...")
        wifi = ensure_campus_wifi()
        if wifi.get("already_on_campus"):
            _safe_print(f"Connected to campus network ({wifi.get('address')}).")
        elif wifi.get("switched") and wifi.get("on_campus"):
            _safe_print(f"Switched Wi-Fi to {wifi.get('ssid')} ({wifi.get('address')}).")
        elif wifi.get("switched"):
            _safe_print(f"Switched to {wifi.get('ssid')}, waiting for campus network...")
        elif wifi.get("error"):
            _safe_print(f"Wi-Fi note: {wifi.get('error')}")

    _safe_print(f"Checking attendance for {username}...")
    try:
        outcome = run_attendance_checkin(username, password, code=args.code or "", status_only=args.status)
    except AuthError as exc:
        _safe_print(f"Error: {exc}", err=True)
        return 3
    except Exception as exc:
        _safe_print(f"Error: {exc}", err=True)
        return 1

    st = outcome["status"]
    if st == "status_only":
        _safe_print(f"\nToday's classes ({outcome['date_iso']}):")
        _safe_print(_format_classes_lines(outcome["classes"]))
        return 0
    if st == "already_signed_in":
        c = outcome["course"]
        title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p)
        _safe_print(f"Already signed in for {title} ({c.get('roomName') or 'Campus'})!")
        return 0
    if st == "none_open":
        _safe_print(f"No open attendance slot right now ({outcome['date_iso']}).")
        _safe_print(_format_classes_lines(outcome["classes"]))
        return 0
    if st == "signed_in":
        for r in outcome["results"]:
            title = " ".join(p for p in (r.get("courseCode"), r.get("courseName")) if p)
            _safe_print(f"Signed in & verified: {title} ({r.get('roomName') or 'Campus'})")
        return 0

    _safe_print(f"Attendance sign-in failed: {outcome.get('message') or 'Unknown error'}", err=True)
    return 1


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass


def run_gui(args: argparse.Namespace) -> int:
    _enable_windows_dpi_awareness()
    import tkinter as tk
    from tkinter import ttk

    BG = "#f6f8f7"
    CARD = "#ffffff"
    GREEN = "#1f4d36"
    GREEN_HOVER = "#163827"
    MUTED = "#4b5563"
    TEXT = "#111827"
    DANGER = "#b91c1c"

    root = tk.Tk()
    root.title("XMUM Attendance")
    root.configure(bg=BG)
    root.resizable(False, False)

    # Window geometry centered on screen
    w, h = 420, 380
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")

    # Load branded icon
    icon_ico = _resource_path("assets/icon.ico")
    icon_png = _resource_path("assets/icon.png")
    logo_img = None
    if sys.platform == "win32" and icon_ico.is_file():
        try:
            root.iconbitmap(str(icon_ico))
        except Exception:
            pass
    if icon_png.is_file():
        try:
            raw_img = tk.PhotoImage(file=str(icon_png))
            # Downsample 1024px PNG smoothly to 64x64 for header display
            logo_img = raw_img.subsample(16, 16)
            root.iconphoto(True, raw_img)
        except Exception:
            logo_img = None

    container = tk.Frame(root, bg=CARD, bd=1, relief="solid", highlightbackground="#e5e7eb", highlightthickness=1)
    container.pack(fill="both", expand=True, padx=18, pady=18)

    header = tk.Frame(container, bg=CARD)
    header.pack(fill="x", padx=18, pady=(16, 8))
    if logo_img is not None:
        lbl_logo = tk.Label(header, image=logo_img, bg=CARD)
        lbl_logo.image = logo_img  # keep reference
        lbl_logo.pack(side="left", padx=(0, 12))

    title_box = tk.Frame(header, bg=CARD)
    title_box.pack(side="left", fill="x", expand=True)
    tk.Label(title_box, text="XMUM Attendance", font=("Segoe UI" if sys.platform == "win32" else "Helvetica Neue", 16, "bold"), fg=GREEN, bg=CARD, anchor="w").pack(fill="x")
    tk.Label(title_box, text="1-Click Classroom Check-In", font=("Segoe UI" if sys.platform == "win32" else "Helvetica Neue", 10), fg=MUTED, bg=CARD, anchor="w").pack(fill="x")

    body = tk.Frame(container, bg=CARD)
    body.pack(fill="both", expand=True, padx=18, pady=8)

    def clear_body() -> None:
        for child in body.winfo_children():
            child.destroy()

    def show_status_screen(pin_code: str = "") -> None:
        clear_body()
        username, password = load_credentials()
        if not username or not password:
            show_login_screen()
            return

        status_var = tk.StringVar(value="Checking campus Wi-Fi...")
        detail_var = tk.StringVar(value=f"Account: {username}")

        lbl_status = tk.Label(
            body, textvariable=status_var, font=("Segoe UI" if sys.platform == "win32" else "Helvetica Neue", 12, "bold"),
            fg=TEXT, bg=CARD, wraplength=340, justify="center"
        )
        lbl_status.pack(pady=(14, 6))

        lbl_detail = tk.Label(
            body, textvariable=detail_var, font=("Segoe UI" if sys.platform == "win32" else "Helvetica Neue", 10),
            fg=MUTED, bg=CARD, wraplength=340, justify="center"
        )
        lbl_detail.pack(pady=(0, 10))

        prog = ttk.Progressbar(body, mode="indeterminate", length=280)
        prog.pack(pady=(0, 12))
        prog.start(12)

        pin_frame = tk.Frame(body, bg=CARD)
        btn_row = tk.Frame(body, bg=CARD)

        def finish_ui(headline: str, details: str, color: str = TEXT, ask_pin: bool = False) -> None:
            prog.stop()
            prog.pack_forget()
            lbl_status.config(fg=color)
            status_var.set(headline)
            detail_var.set(details)

            if ask_pin:
                pin_frame.pack(pady=(4, 8))
                tk.Label(pin_frame, text="Attendance PIN / Code:", bg=CARD, fg=TEXT).pack(side="left", padx=(0, 6))
                pin_entry = tk.Entry(pin_frame, width=12, font=("Segoe UI", 11), justify="center")
                pin_entry.pack(side="left", padx=(0, 6))
                pin_entry.focus_set()

                def submit_pin() -> None:
                    val = pin_entry.get().strip()
                    if val:
                        show_status_screen(pin_code=val)

                tk.Button(
                    pin_frame, text="Submit", command=submit_pin, bg=GREEN, fg="white",
                    activebackground=GREEN_HOVER, relief="flat", padx=10, pady=3
                ).pack(side="left")

            btn_row.pack(side="bottom", fill="x", pady=(10, 6))
            tk.Button(btn_row, text="Check Again", command=lambda: show_status_screen(), bg=GREEN, fg="white", relief="flat", padx=10, pady=5).pack(side="left")
            tk.Button(
                btn_row, text="Switch Account",
                command=lambda: (clear_credentials(), show_login_screen()),
                bg="#e5e7eb", fg=TEXT, relief="flat", padx=10, pady=5
            ).pack(side="left", padx=8)
            tk.Button(btn_row, text="Close", command=root.destroy, bg="#e5e7eb", fg=TEXT, relief="flat", padx=10, pady=5).pack(side="right")

        def worker() -> None:
            try:
                if not args.no_wifi_switch and not args.status:
                    wifi = ensure_campus_wifi()
                    if wifi.get("switched") and wifi.get("on_campus"):
                        root.after(0, lambda: detail_var.set(f"Switched Wi-Fi to {wifi.get('ssid')}"))
                    elif wifi.get("already_on_campus"):
                        root.after(0, lambda: detail_var.set("Connected to campus network"))

                root.after(0, lambda: status_var.set(f"Signing in as {username}..."))
                outcome = run_attendance_checkin(username, password, code=pin_code or args.code or "", status_only=args.status)
                st = outcome["status"]

                if st == "signed_in":
                    lines = [f"{r['courseCode']} {r['courseName']} ({r['roomName'] or 'Campus'})".strip() for r in outcome["results"]]
                    root.after(0, lambda: finish_ui("Attendance Confirmed!", "\n".join(lines), GREEN))
                elif st == "already_signed_in":
                    c = outcome["course"]
                    label = f"{c.get('courseCode') or ''} {c.get('courseName') or ''}".strip()
                    root.after(0, lambda: finish_ui("Already Signed In", f"{label} ({c.get('roomName') or 'Campus'})", GREEN))
                elif st == "none_open":
                    root.after(0, lambda: finish_ui("No Open Attendance Right Now", _format_classes_lines(outcome["classes"]), MUTED))
                elif st == "status_only":
                    root.after(0, lambda: finish_ui(f"Classes ({outcome['date_iso']})", _format_classes_lines(outcome["classes"]), TEXT))
                else:
                    msg = outcome.get("message") or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
                    needs_pin = any(k in msg.lower() for k in ("code", "pin", "验证码", "签到码", "口令"))
                    root.after(0, lambda: finish_ui("Sign-In Failed", msg, DANGER, ask_pin=needs_pin))
            except AuthError as exc:
                root.after(0, lambda: finish_ui("CAS Login Rejected", str(exc), DANGER))
            except Exception as exc:
                root.after(0, lambda: finish_ui("Connection Error", str(exc), DANGER))

        threading.Thread(target=worker, daemon=True).start()

    def show_login_screen() -> None:
        clear_body()
        tk.Label(body, text="Enter your XMUM credentials once (stored locally on this device only):", fg=MUTED, bg=CARD, wraplength=340, justify="left").pack(anchor="w", pady=(6, 10))

        tk.Label(body, text="Student ID (e.g. DSC2502221):", fg=TEXT, bg=CARD).pack(anchor="w")
        ent_user = tk.Entry(body, width=32, font=("Segoe UI", 11))
        ent_user.pack(fill="x", pady=(2, 10))
        ent_user.focus_set()

        tk.Label(body, text="CAS Password:", fg=TEXT, bg=CARD).pack(anchor="w")
        ent_pass = tk.Entry(body, width=32, show="•", font=("Segoe UI", 11))
        ent_pass.pack(fill="x", pady=(2, 8))

        err_var = tk.StringVar(value="")
        tk.Label(body, textvariable=err_var, fg=DANGER, bg=CARD).pack(anchor="w")

        def on_save() -> None:
            u = ent_user.get().strip().upper()
            p = ent_pass.get()
            if not u or not p:
                err_var.set("Both Student ID and password are required.")
                return
            save_credentials(u, p)
            show_status_screen()

        ent_pass.bind("<Return>", lambda _e: on_save())
        tk.Button(body, text="Save & Check In", command=on_save, bg=GREEN, fg="white", relief="flat", padx=14, pady=7).pack(pady=(10, 4), fill="x")

    if args.reset:
        clear_credentials()
    u, p = load_credentials()
    if u and p:
        show_status_screen()
    else:
        show_login_screen()

    root.mainloop()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="1-click local XMUM classroom attendance check-in")
    parser.add_argument("--cli", action="store_true", help="Run in terminal mode without GUI")
    parser.add_argument("--status", "-s", action="store_true", help="Show today's class attendance status only")
    parser.add_argument("--code", "-c", default="", help="Optional lecturer attendance PIN/code")
    parser.add_argument("--reset", action="store_true", help="Reset saved credentials")
    parser.add_argument("--no-wifi-switch", action="store_true", help="Do not automatically switch Wi-Fi")
    args = parser.parse_args(argv)

    if args.cli:
        return run_cli(args)

    try:
        return run_gui(args)
    except Exception:
        return run_cli(args)
