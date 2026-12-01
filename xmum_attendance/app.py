"""Desktop GUI (Windows 10/11 & macOS) and CLI entrypoints for XMUM Attendance."""
from __future__ import annotations

import argparse
import ctypes
import getpass
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .client import (
    AuthError,
    get_status_code,
    is_open_for_student,
    is_signed_in,
    run_attendance_checkin,
)
from .credentials import (
    clear_credentials,
    load_credentials,
    load_prefs,
    save_credentials,
    save_prefs,
)
from .notifier import AttendanceWatcher
from .room_ap import check_room_ap_match, get_current_wifi_info, report_verified_room_ap
from .updater import apply_update, check_for_update
from .wifi import ensure_campus_wifi

# Explicit light palette so macOS Dark Mode / Aqua defaults never bleed through.
PALETTE = {
    "BG": "#F3F6F4",
    "SURFACE": "#FFFFFF",
    "SURFACE_ALT": "#F7FAF8",
    "BORDER": "#DCE4DF",
    "INPUT_BORDER": "#CFD8D3",
    "DIVIDER": "#E6ECE8",
    "PRIMARY": "#164630",
    "PRIMARY_HOVER": "#0F3523",
    "PRIMARY_ACTIVE": "#0A2619",
    "SEC_BG": "#EDF1EE",
    "SEC_HOVER": "#E0E7E2",
    "SEC_BORDER": "#D1DBD5",
    "TEXT": "#111827",
    "MUTED": "#52605A",
    "SUBTLE": "#73827B",
    "PLACEHOLDER": "#9CA3AF",
    "SUCCESS_BG": "#E8F5EE",
    "SUCCESS_FG": "#14532D",
    "WARN_BG": "#FEF3C7",
    "WARN_FG": "#92400E",
    "DANGER_BG": "#FEE2E2",
    "DANGER_FG": "#B91C1C",
    "NEUTRAL_BG": "#EEF2EF",
    "NEUTRAL_FG": "#4B5563",
}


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
        username = input("  XMUM Student ID (e.g. CST2309001): ").strip().upper()
        password = getpass.getpass("  XMUM CAS Password (hidden): ")
        if not username or not password:
            _safe_print("Student ID and password are required.", err=True)
            return 1
        save_credentials(username, password)
        _safe_print("Credentials saved locally.\n")

    if args.watch:
        _safe_print(f"Watching schedule in read-only mode for {username} (Ctrl+C to stop)...")

        def on_open(newly_opened: List[Dict[str, Any]], _all: List[Dict[str, Any]]) -> None:
            for c in newly_opened:
                title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p)
                _safe_print(f"[OPEN] {title} ({c.get('roomName') or 'Campus'}) is now open!")

        def on_err(exc: Exception) -> None:
            _safe_print(f"Watch note: {exc}", err=True)

        watcher = AttendanceWatcher(username, password, on_open_classes=on_open, on_error=on_err)
        watcher.start()
        try:
            while watcher.is_running():
                time.sleep(1.0)
        except KeyboardInterrupt:
            _safe_print("\nStopped watching.")
        finally:
            watcher.stop()
        return 0

    if not args.no_wifi_switch and not args.status:
        prefs = load_prefs()
        do_refresh = (not args.no_wifi_refresh) and bool(prefs.get("refresh_wifi", True))
        _safe_print("Refreshing campus Wi-Fi AP..." if do_refresh else "Checking campus Wi-Fi...")
        wifi = ensure_campus_wifi(force_refresh=do_refresh)
        if wifi.get("already_on_campus"):
            _safe_print(f"Connected to campus network ({wifi.get('address')}).")
        elif wifi.get("switched") and wifi.get("on_campus"):
            verb = "Refreshed Wi-Fi AP on" if wifi.get("refreshed") else "Switched Wi-Fi to"
            _safe_print(f"{verb} {wifi.get('ssid')} ({wifi.get('address')}).")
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
        try:
            sync_on = (not args.no_ap_sync) and bool(load_prefs().get("sync_room_ap", True))
            report_verified_room_ap(c.get("roomName") or "", get_current_wifi_info(), sync_enabled=sync_on)
        except Exception:
            pass
        return 0
    if st == "none_open":
        _safe_print(f"No open attendance slot right now ({outcome['date_iso']}).")
        _safe_print(_format_classes_lines(outcome["classes"]))
        return 0
    if st == "signed_in":
        sync_on = (not args.no_ap_sync) and bool(load_prefs().get("sync_room_ap", True))
        for r in outcome["results"]:
            title = " ".join(p for p in (r.get("courseCode"), r.get("courseName")) if p)
            _safe_print(f"Signed in & verified: {title} ({r.get('roomName') or 'Campus'})")
            try:
                report_verified_room_ap(r.get("roomName") or "", get_current_wifi_info(), sync_enabled=sync_on)
            except Exception:
                pass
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


def _ui_font() -> str:
    if sys.platform == "win32":
        return "Segoe UI"
    if sys.platform == "darwin":
        return "Helvetica Neue"
    return "DejaVu Sans"


def run_gui(args: argparse.Namespace) -> int:
    _enable_windows_dpi_awareness()
    import tkinter as tk

    FONT = _ui_font()
    C = PALETTE

    def draw_round_rect(
        canvas: tk.Canvas,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        radius: float,
        **kwargs: Any,
    ) -> int:
        r = min(radius, max(2.0, (x2 - x1) / 2.0), max(2.0, (y2 - y1) / 2.0))
        pts = [
            x1 + r, y1,
            x1 + r, y1,
            x2 - r, y1,
            x2 - r, y1,
            x2, y1,
            x2, y1 + r,
            x2, y1 + r,
            x2, y2 - r,
            x2, y2 - r,
            x2, y2,
            x2 - r, y2,
            x2 - r, y2,
            x1 + r, y2,
            x1 + r, y2,
            x1, y2,
            x1, y2 - r,
            x1, y2 - r,
            x1, y1 + r,
            x1, y1 + r,
            x1, y1,
        ]
        return canvas.create_polygon(pts, smooth=True, **kwargs)

    class RoundedButton(tk.Canvas):
        def __init__(
            self,
            parent: tk.Misc,
            text: str,
            command: Callable[[], None],
            variant: str = "primary",
            width: int = 120,
            height: int = 38,
            radius: int = 9,
            font_size: int = 10,
            bg_parent: Optional[str] = None,
        ) -> None:
            parent_bg = bg_parent or str(parent.cget("bg"))
            super().__init__(
                parent,
                width=width,
                height=height,
                bg=parent_bg,
                highlightthickness=0,
                bd=0,
                cursor="hand2",
            )
            self._command = command
            self._text = text
            self._variant = variant
            self._radius = radius
            self._font = (FONT, font_size, "bold")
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
                return "#DCE4DF", "#8A9690", "#D1DBD5"
            if self._variant == "primary":
                if self._pressed:
                    return C["PRIMARY_ACTIVE"], "#FFFFFF", C["PRIMARY_ACTIVE"]
                if self._hovered:
                    return C["PRIMARY_HOVER"], "#FFFFFF", C["PRIMARY_HOVER"]
                return C["PRIMARY"], "#FFFFFF", C["PRIMARY"]
            if self._pressed:
                return "#D5DFD9", C["TEXT"], C["SEC_BORDER"]
            if self._hovered:
                return C["SEC_HOVER"], C["TEXT"], C["SEC_BORDER"]
            return C["SEC_BG"], C["TEXT"], C["SEC_BORDER"]

        def _redraw(self) -> None:
            self.delete("all")
            w = max(self.winfo_width(), int(self.cget("width")))
            h = max(self.winfo_height(), int(self.cget("height")))
            fill, fg, outline = self._colors()
            draw_round_rect(
                self, 1, 1, w - 2, h - 2, self._radius,
                fill=fill, outline=outline, width=1,
            )
            self.create_text(w / 2, h / 2, text=self._text, fill=fg, font=self._font)

        def set_text(self, text: str) -> None:
            self._text = text
            self._redraw()

        def set_variant(self, variant: str) -> None:
            self._variant = variant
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
                self._redraw()

        def _on_release(self, _e: Any) -> None:
            was_pressed = self._pressed
            self._pressed = False
            self._redraw()
            if was_pressed and not self._disabled and self._hovered:
                self._command()

    class StyledEntry(tk.Frame):
        def __init__(
            self,
            parent: tk.Misc,
            placeholder: str = "",
            is_password: bool = False,
            on_submit: Optional[Callable[[], None]] = None,
        ) -> None:
            super().__init__(parent, bg=C["INPUT_BORDER"], padx=1, pady=1)
            self._placeholder = placeholder
            self._is_password = is_password
            self._showing_placeholder = False
            self._revealed = False

            inner = tk.Frame(self, bg=C["SURFACE"], padx=10, pady=8)
            inner.pack(fill="x", expand=True)

            self.entry = tk.Entry(
                inner,
                font=(FONT, 11),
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
                    font=(FONT, 9, "bold"),
                    bg=C["SURFACE"],
                    fg=C["MUTED"],
                    cursor="hand2",
                    padx=4,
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
            self.config(bg=C["PRIMARY"])
            if self._showing_placeholder:
                self._showing_placeholder = False
                self.entry.delete(0, "end")
                self.entry.config(show="•" if (self._is_password and not self._revealed) else "", fg=C["TEXT"])

        def _on_focus_out(self, _e: Any) -> None:
            self.config(bg=C["INPUT_BORDER"])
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

    class StatusBadge(tk.Canvas):
        def __init__(self, parent: tk.Misc, kind: str = "ok", bg_color: Optional[str] = None) -> None:
            bg = bg_color or C["SURFACE"]
            super().__init__(parent, width=48, height=48, bg=bg, highlightthickness=0, bd=0)
            if kind == "ok":
                fill, fg = C["SUCCESS_BG"], C["SUCCESS_FG"]
            elif kind == "warn":
                fill, fg = C["WARN_BG"], C["WARN_FG"]
            else:
                fill, fg = C["DANGER_BG"], C["DANGER_FG"]

            self.create_oval(3, 3, 45, 45, fill=fill, outline=fill)
            if kind == "ok":
                self.create_line(15, 25, 21, 31, 34, 17, fill=fg, width=3.2, capstyle="round", joinstyle="round")
            elif kind == "warn":
                self.create_oval(21, 21, 27, 27, fill=fg, outline=fg)
            else:
                self.create_line(24, 14, 24, 27, fill=fg, width=3.2, capstyle="round")
                self.create_oval(22.3, 31.5, 25.7, 34.9, fill=fg, outline=fg)

    class SmoothProgressBar(tk.Canvas):
        def __init__(self, parent: tk.Misc, width: int = 280, height: int = 8) -> None:
            super().__init__(parent, width=width, height=height, bg=C["SURFACE"], highlightthickness=0, bd=0)
            self._bar_w = width
            self._bar_h = height
            self._pos = 0.0
            self._dir = 1
            self._running = False
            self._after_id: Optional[str] = None

        def start(self) -> None:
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
            self.delete("all")
            draw_round_rect(self, 0, 0, self._bar_w - 1, self._bar_h - 1, 4, fill="#E5ECE8", outline="")
            pill_w = 88
            max_x = self._bar_w - pill_w
            self._pos += self._dir * 5.0
            if self._pos >= max_x:
                self._pos = float(max_x)
                self._dir = -1
            elif self._pos <= 0:
                self._pos = 0.0
                self._dir = 1
            draw_round_rect(
                self,
                self._pos,
                0,
                self._pos + pill_w,
                self._bar_h - 1,
                4,
                fill=C["PRIMARY"],
                outline="",
            )
            self._after_id = self.after(18, self._tick)

    root = tk.Tk()
    root.title("XMUM Attendance")
    root.configure(bg=C["BG"])
    root.resizable(False, False)

    win_w, win_h = 460, 510
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{win_w}x{win_h}+{(sw - win_w) // 2}+{(sh - win_h) // 2}")

    # Window & crisp header logo
    icon_ico = _resource_path("assets/icon.ico")
    icon_png = _resource_path("assets/icon.png")
    icon_52 = _resource_path("assets/icon-52.png")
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
    if icon_52.is_file():
        try:
            header_logo = tk.PhotoImage(file=str(icon_52))
        except Exception:
            header_logo = None
    elif icon_png.is_file():
        try:
            header_logo = tk.PhotoImage(file=str(icon_png)).subsample(20, 20)
        except Exception:
            header_logo = None

    # Top Header Bar
    header = tk.Frame(root, bg=C["SURFACE"], padx=20, pady=14)
    header.pack(fill="x")
    tk.Frame(root, bg=C["DIVIDER"], height=1).pack(fill="x")

    if header_logo is not None:
        lbl_logo = tk.Label(header, image=header_logo, bg=C["SURFACE"], bd=0)
        lbl_logo.image = header_logo
        lbl_logo.pack(side="left", padx=(0, 12))

    title_box = tk.Frame(header, bg=C["SURFACE"])
    title_box.pack(side="left", fill="x", expand=True)
    tk.Label(
        title_box, text="XMUM Attendance",
        font=(FONT, 15, "bold"), fg=C["PRIMARY"], bg=C["SURFACE"], anchor="w",
    ).pack(fill="x")
    tk.Label(
        title_box, text="1-Click Classroom Check-In",
        font=(FONT, 10), fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
    ).pack(fill="x", pady=(1, 0))

    ver_pill = tk.Frame(header, bg=C["BORDER"], padx=1, pady=1)
    ver_pill.pack(side="right", anchor="n", pady=2)
    tk.Label(
        ver_pill, text=f"v{__version__}",
        font=(FONT, 9, "bold"), fg=C["MUTED"], bg=C["BG"], padx=8, pady=2,
    ).pack()

    # Auto-update banner slot (shown smoothly when a newer release exists)
    banner_slot = tk.Frame(root, bg=C["BG"])
    banner_slot.pack(fill="x", padx=20)

    def show_update_banner(update_info: Dict[str, Any]) -> None:
        for child in banner_slot.winfo_children():
            child.destroy()
        wrap = tk.Frame(banner_slot, bg="#BFE3CE", padx=1, pady=1)
        wrap.pack(fill="x", pady=(12, 0))
        bar = tk.Frame(wrap, bg=C["SUCCESS_BG"], padx=12, pady=8)
        bar.pack(fill="x")

        msg_var = tk.StringVar(value=f"Update v{update_info['version']} available")
        tk.Label(
            bar, textvariable=msg_var, font=(FONT, 10, "bold"),
            fg=C["SUCCESS_FG"], bg=C["SUCCESS_BG"], anchor="w",
        ).pack(side="left", fill="x", expand=True)

        upd_btn_holder = [None]

        def on_update() -> None:
            btn = upd_btn_holder[0]
            if btn is not None:
                btn.set_disabled(True)
                btn.set_text("Updating...")

            def run_upd() -> None:
                try:
                    res = apply_update(
                        update_info,
                        on_progress=lambda m: root.after(0, lambda m=m: msg_var.set(m)),
                    )
                    status = res.get("status", "")
                    if status == "restarting":
                        root.after(0, lambda: msg_var.set(res.get("message", "Restarting...")))
                        root.after(250, root.destroy)
                    else:
                        root.after(0, lambda: (
                            msg_var.set(res.get("message", "Update complete!")),
                            btn.set_text("Done") if btn is not None else None,
                        ))
                except Exception as exc:
                    root.after(0, lambda exc=exc: (
                        msg_var.set(f"Update error: {exc}"),
                        btn.set_disabled(False) if btn is not None else None,
                        btn.set_text("Retry") if btn is not None else None,
                    ))

            threading.Thread(target=run_upd, daemon=True).start()

        btn = RoundedButton(
            bar, text="Update Now", command=on_update,
            variant="primary", width=98, height=28, radius=7, font_size=9,
            bg_parent=C["SUCCESS_BG"],
        )
        btn.pack(side="right", padx=(8, 0))
        upd_btn_holder[0] = btn

    # Main content frame + bottom footer slot
    main_area = tk.Frame(root, bg=C["BG"], padx=20, pady=16)
    main_area.pack(fill="both", expand=True)

    card_border = tk.Frame(main_area, bg=C["BORDER"], padx=1, pady=1)
    card_border.pack(fill="both", expand=True)
    card = tk.Frame(card_border, bg=C["SURFACE"], padx=20, pady=18)
    card.pack(fill="both", expand=True)

    controls_slot = tk.Frame(main_area, bg=C["BG"])
    controls_slot.pack(fill="x", pady=(10, 0))

    footer_slot = tk.Frame(main_area, bg=C["BG"])
    footer_slot.pack(fill="x", pady=(10, 0))

    prefs: Dict[str, Any] = load_prefs()
    watcher_ref: List[Optional[AttendanceWatcher]] = [None]
    active_progress: List[SmoothProgressBar] = []

    def stop_watcher() -> None:
        w = watcher_ref[0]
        if w is not None:
            w.stop()
            watcher_ref[0] = None

    def on_close() -> None:
        stop_watcher()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)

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

    def make_pill(parent: tk.Misc, text: str, bg: str, fg: str) -> tk.Label:
        return tk.Label(parent, text=text, font=(FONT, 9, "bold"), bg=bg, fg=fg, padx=8, pady=3)

    def render_classes_list(classes: List[Dict[str, Any]]) -> None:
        if not classes:
            tk.Label(
                card, text="No classes scheduled today.",
                font=(FONT, 10), fg=C["MUTED"], bg=C["SURFACE"],
            ).pack(pady=(12, 6))
            return

        list_box = tk.Frame(card, bg=C["SURFACE"])
        list_box.pack(fill="x", pady=(8, 2))
        for idx, c in enumerate(classes[:4]):
            row_wrap = tk.Frame(list_box, bg=C["BORDER"], padx=1, pady=1)
            row_wrap.pack(fill="x", pady=(0 if idx == 0 else 6, 0))
            row = tk.Frame(row_wrap, bg=C["SURFACE_ALT"], padx=10, pady=7)
            row.pack(fill="x")

            left = tk.Frame(row, bg=C["SURFACE_ALT"])
            left.pack(side="left", fill="x", expand=True)
            title = " ".join(p for p in (c.get("courseCode"), c.get("courseName")) if p) or "Class"
            if len(title) > 28:
                title = title[:27].rstrip() + "…"
            room = c.get("roomName") or "Campus"
            time_str = f"{c.get('startClassTime') or '--:--'}–{c.get('endClassTime') or '--:--'}"

            tk.Label(
                left, text=title, font=(FONT, 10, "bold"),
                fg=C["TEXT"], bg=C["SURFACE_ALT"], anchor="w",
            ).pack(fill="x")
            tk.Label(
                left, text=f"{time_str}  ·  {room}", font=(FONT, 9),
                fg=C["MUTED"], bg=C["SURFACE_ALT"], anchor="w",
            ).pack(fill="x")

            if is_signed_in(c):
                badge_txt, b_bg, b_fg = "Signed In", C["SUCCESS_BG"], C["SUCCESS_FG"]
            elif is_open_for_student(c):
                badge_txt, b_bg, b_fg = "OPEN", C["WARN_BG"], C["WARN_FG"]
            elif get_status_code(c) == "2":
                badge_txt, b_bg, b_fg = "N/A", C["NEUTRAL_BG"], C["NEUTRAL_FG"]
            else:
                badge_txt, b_bg, b_fg = "Not Open", C["NEUTRAL_BG"], C["NEUTRAL_FG"]

            make_pill(row, badge_txt, b_bg, b_fg).pack(side="right", padx=(8, 0))

    def start_watcher_if_enabled() -> None:
        stop_watcher()
        if not prefs.get("watch_enabled"):
            return
        u, p = load_credentials()
        if not u or not p:
            return

        def on_open(newly_opened: List[Dict[str, Any]], all_classes: List[Dict[str, Any]]) -> None:
            if newly_opened and root.winfo_exists():
                root.after(0, lambda c=newly_opened[0], a=all_classes: show_open_alert(c, a))

        w = AttendanceWatcher(u, p, on_open_classes=on_open)
        watcher_ref[0] = w
        w.start()

    def make_checkbox(
        parent: tk.Misc,
        label: str,
        pref_key: str,
        default_val: bool,
    ) -> tk.Frame:
        chk_frame = tk.Frame(parent, bg=C["BG"], cursor="hand2")
        chk_canvas = tk.Canvas(chk_frame, width=17, height=17, bg=C["BG"], highlightthickness=0, bd=0, cursor="hand2")
        chk_canvas.pack(side="left")
        chk_lbl = tk.Label(
            chk_frame, text=label, font=(FONT, 9, "bold"),
            fg=C["MUTED"], bg=C["BG"], padx=5, cursor="hand2",
        )
        chk_lbl.pack(side="left")

        def draw() -> None:
            chk_canvas.delete("all")
            checked = bool(prefs.get(pref_key, default_val))
            if checked:
                draw_round_rect(chk_canvas, 1, 1, 16, 16, 4, fill=C["PRIMARY"], outline=C["PRIMARY"], width=1)
                chk_canvas.create_line(4.5, 9.0, 7.5, 12.0, 13.0, 5.5, fill="#FFFFFF", width=2.0, capstyle="round", joinstyle="round")
            else:
                draw_round_rect(chk_canvas, 1, 1, 16, 16, 4, fill=C["SURFACE"], outline=C["INPUT_BORDER"], width=1)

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
        sync_on = (not args.no_ap_sync) and bool(prefs.get("sync_room_ap", True))

        def bg() -> None:
            try:
                report_verified_room_ap(room, get_current_wifi_info(), sync_enabled=sync_on)
            except Exception:
                pass

        threading.Thread(target=bg, daemon=True).start()

    def build_controls_and_footer() -> None:
        ctrl_row = tk.Frame(controls_slot, bg=C["BG"])
        ctrl_row.pack(fill="x")

        make_checkbox(ctrl_row, "Refresh Wi-Fi", "refresh_wifi", True).pack(side="left")
        make_checkbox(ctrl_row, "Sync APs", "sync_room_ap", True).pack(side="left", padx=(10, 0))

        watch_btn_holder: List[Optional[RoundedButton]] = [None]

        def toggle_watch() -> None:
            new_val = not bool(prefs.get("watch_enabled", False))
            prefs["watch_enabled"] = new_val
            save_prefs(prefs)
            btn = watch_btn_holder[0]
            if btn is not None:
                btn.set_text("Watch: ON" if new_val else "Watch: OFF")
                btn.set_variant("primary" if new_val else "secondary")
            if new_val:
                start_watcher_if_enabled()
            else:
                stop_watcher()

        watch_on = bool(prefs.get("watch_enabled", False))
        watch_btn = RoundedButton(
            ctrl_row,
            text="Watch: ON" if watch_on else "Watch: OFF",
            command=toggle_watch,
            variant="primary" if watch_on else "secondary",
            width=102,
            height=28,
            radius=7,
            font_size=9,
            bg_parent=C["BG"],
        )
        watch_btn.pack(side="right")
        watch_btn_holder[0] = watch_btn

        btn_check = RoundedButton(
            footer_slot, text="Check Again", command=lambda: show_status_screen(),
            variant="primary", width=130, height=38, bg_parent=C["BG"],
        )
        btn_check.pack(side="left")

        btn_switch = RoundedButton(
            footer_slot, text="Switch Account",
            command=lambda: (stop_watcher(), clear_credentials(), show_login_screen()),
            variant="secondary", width=140, height=38, bg_parent=C["BG"],
        )
        btn_switch.pack(side="left", padx=(10, 0))

        btn_close = RoundedButton(
            footer_slot, text="Close", command=on_close,
            variant="secondary", width=96, height=38, bg_parent=C["BG"],
        )
        btn_close.pack(side="right")

    def show_open_alert(course: Dict[str, Any], _all_classes: Optional[List[Dict[str, Any]]] = None) -> None:
        clear_content()
        StatusBadge(card, kind="warn").pack(pady=(2, 6))
        tk.Label(
            card, text="Attendance Open Now", font=(FONT, 14, "bold"),
            fg=C["WARN_FG"], bg=C["SURFACE"],
        ).pack()
        tk.Label(
            card, text="Check in once you are seated inside the classroom.",
            font=(FONT, 9), fg=C["MUTED"], bg=C["SURFACE"],
        ).pack(pady=(2, 10))

        info_wrap = tk.Frame(card, bg=C["BORDER"], padx=1, pady=1)
        info_wrap.pack(fill="x", pady=(0, 12))
        info = tk.Frame(info_wrap, bg=C["SURFACE_ALT"], padx=14, pady=10)
        info.pack(fill="x")

        top_row = tk.Frame(info, bg=C["SURFACE_ALT"])
        top_row.pack(fill="x")
        title = " ".join(p for p in (course.get("courseCode"), course.get("courseName")) if p) or "Classroom Session"
        tk.Label(
            top_row, text=title, font=(FONT, 11, "bold"),
            fg=C["TEXT"], bg=C["SURFACE_ALT"], anchor="w", wraplength=255, justify="left",
        ).pack(side="left", fill="x", expand=True)
        make_pill(top_row, "OPEN", C["WARN_BG"], C["WARN_FG"]).pack(side="right", padx=(8, 0))

        room = course.get("roomName") or "Campus"
        time_range = ""
        if course.get("startClassTime") and course.get("endClassTime"):
            time_range = f"  ·  {course.get('startClassTime')}–{course.get('endClassTime')}"
        tk.Label(
            info, text=f"Room {room}{time_range}", font=(FONT, 10),
            fg=C["MUTED"], bg=C["SURFACE_ALT"], anchor="w",
        ).pack(fill="x", pady=(4, 0))

        ap_var = tk.StringVar(value="Checking classroom Wi-Fi AP...")
        lbl_ap = tk.Label(
            info, textvariable=ap_var, font=(FONT, 9, "bold"),
            fg=C["SUBTLE"], bg=C["SURFACE_ALT"], anchor="w",
        )
        lbl_ap.pack(fill="x", pady=(4, 0))

        def check_ap_bg() -> None:
            sync_on = (not args.no_ap_sync) and bool(prefs.get("sync_room_ap", True))
            res = check_room_ap_match(str(room), sync_enabled=sync_on)
            st = res.get("status", "unknown")
            msg = str(res.get("message") or "")
            color = C["SUCCESS_FG"] if st == "matched" else (C["WARN_FG"] if st == "different_ap" else C["SUBTLE"])
            if lbl_ap.winfo_exists():
                root.after(0, lambda m=msg, col=color: (ap_var.set(m), lbl_ap.config(fg=col)) if lbl_ap.winfo_exists() else None)

        threading.Thread(target=check_ap_bg, daemon=True).start()

        cta_label = "Refresh Wi-Fi & Check In" if prefs.get("refresh_wifi", True) else "Check In Now"
        RoundedButton(
            card, text=cta_label, command=lambda: show_status_screen(),
            variant="primary", width=376, height=40, radius=9, font_size=11,
            bg_parent=C["SURFACE"],
        ).pack(fill="x")

        build_controls_and_footer()

    def show_status_screen(pin_code: str = "") -> None:
        clear_content()
        username, password = load_credentials()
        if not username or not password:
            show_login_screen()
            return

        do_refresh = (not args.no_wifi_refresh) and bool(prefs.get("refresh_wifi", True))
        init_status = "Refreshing campus Wi-Fi AP..." if (do_refresh and not args.no_wifi_switch and not args.status) else "Checking campus Wi-Fi..."
        status_var = tk.StringVar(value=init_status)
        detail_var = tk.StringVar(value=f"Account · {username}")

        center_box = tk.Frame(card, bg=C["SURFACE"])
        center_box.pack(expand=True, fill="both")

        lbl_status = tk.Label(
            center_box, textvariable=status_var, font=(FONT, 13, "bold"),
            fg=C["TEXT"], bg=C["SURFACE"], wraplength=370, justify="center",
        )
        lbl_status.pack(pady=(34, 6))

        lbl_detail = tk.Label(
            center_box, textvariable=detail_var, font=(FONT, 10),
            fg=C["MUTED"], bg=C["SURFACE"], wraplength=370, justify="center",
        )
        lbl_detail.pack(pady=(0, 18))

        prog = SmoothProgressBar(center_box, width=260, height=8)
        prog.pack()
        prog.start()
        active_progress.append(prog)

        def finish_course(headline: str, badge_label: str, course: Dict[str, Any]) -> None:
            clear_content()
            StatusBadge(card, kind="ok").pack(pady=(6, 10))
            tk.Label(
                card, text=headline, font=(FONT, 14, "bold"),
                fg=C["SUCCESS_FG"], bg=C["SURFACE"],
            ).pack()
            tk.Label(
                card, text=f"Signed in as {username}", font=(FONT, 9),
                fg=C["SUBTLE"], bg=C["SURFACE"],
            ).pack(pady=(2, 14))

            info_wrap = tk.Frame(card, bg=C["BORDER"], padx=1, pady=1)
            info_wrap.pack(fill="x", pady=(2, 4))
            info = tk.Frame(info_wrap, bg=C["SURFACE_ALT"], padx=14, pady=12)
            info.pack(fill="x")

            top_row = tk.Frame(info, bg=C["SURFACE_ALT"])
            top_row.pack(fill="x")
            title = " ".join(p for p in (course.get("courseCode"), course.get("courseName")) if p) or "Classroom Session"
            tk.Label(
                top_row, text=title, font=(FONT, 11, "bold"),
                fg=C["TEXT"], bg=C["SURFACE_ALT"], anchor="w", wraplength=255, justify="left",
            ).pack(side="left", fill="x", expand=True)
            make_pill(top_row, badge_label, C["SUCCESS_BG"], C["SUCCESS_FG"]).pack(side="right", padx=(8, 0))

            room = course.get("roomName") or "Campus"
            time_range = ""
            if course.get("startClassTime") and course.get("endClassTime"):
                time_range = f"  ·  {course.get('startClassTime')}–{course.get('endClassTime')}"
            tk.Label(
                info, text=f"Room {room}{time_range}", font=(FONT, 10),
                fg=C["MUTED"], bg=C["SURFACE_ALT"], anchor="w",
            ).pack(fill="x", pady=(4, 0))

            build_controls_and_footer()
            launch_ap_report(course)
            start_watcher_if_enabled()

        def finish_classes(headline: str, subtitle: str, classes: List[Dict[str, Any]]) -> None:
            clear_content()
            hdr = tk.Frame(card, bg=C["SURFACE"])
            hdr.pack(fill="x", pady=(0, 4))
            tk.Label(
                hdr, text=headline, font=(FONT, 12, "bold"),
                fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x")
            tk.Label(
                hdr, text=subtitle, font=(FONT, 9),
                fg=C["MUTED"], bg=C["SURFACE"], anchor="w",
            ).pack(fill="x", pady=(2, 0))
            render_classes_list(classes)
            build_controls_and_footer()
            start_watcher_if_enabled()

        def finish_error(headline: str, msg: str, ask_pin: bool = False) -> None:
            clear_content()
            StatusBadge(card, kind="err").pack(pady=(6 if ask_pin else 14, 10))
            tk.Label(
                card, text=headline, font=(FONT, 13, "bold"),
                fg=C["DANGER_FG"], bg=C["SURFACE"],
            ).pack()
            tk.Label(
                card, text=msg, font=(FONT, 10), fg=C["MUTED"], bg=C["SURFACE"],
                wraplength=360, justify="center",
            ).pack(pady=(6, 12))

            if ask_pin:
                pin_row = tk.Frame(card, bg=C["SURFACE"])
                pin_row.pack(pady=(2, 4))

                def submit_pin() -> None:
                    val = pin_entry.get_value().strip()
                    if val:
                        show_status_screen(pin_code=val)

                pin_entry = StyledEntry(pin_row, placeholder="Enter PIN", on_submit=submit_pin)
                pin_entry.pack(side="left", ipadx=24)
                RoundedButton(
                    pin_row, text="Submit", command=submit_pin,
                    variant="primary", width=94, height=36, bg_parent=C["SURFACE"],
                ).pack(side="left", padx=(8, 0))
                pin_entry.entry.focus_set()

            build_controls_and_footer()
            start_watcher_if_enabled()

        def worker() -> None:
            try:
                if not args.no_wifi_switch and not args.status:
                    wifi = ensure_campus_wifi(force_refresh=do_refresh)
                    if wifi.get("switched") and wifi.get("on_campus"):
                        verb = "Refreshed Wi-Fi AP on" if wifi.get("refreshed") else "Switched Wi-Fi to"
                        root.after(0, lambda s=wifi.get("ssid"), v=verb: detail_var.set(f"{v} {s}"))
                    elif wifi.get("already_on_campus"):
                        root.after(0, lambda: detail_var.set("Connected to campus network"))

                root.after(0, lambda: status_var.set(f"Signing in as {username}..."))
                outcome = run_attendance_checkin(
                    username, password, code=pin_code or args.code or "", status_only=args.status
                )
                st = outcome["status"]

                if st == "signed_in":
                    first = outcome["results"][0]
                    root.after(0, lambda: finish_course("Attendance Confirmed!", "Verified", first))
                elif st == "already_signed_in":
                    root.after(0, lambda: finish_course("Already Signed In", "Signed In", outcome["course"]))
                elif st == "none_open":
                    root.after(0, lambda: finish_classes(
                        "No Open Attendance Right Now",
                        f"Today's schedule ({outcome['date_iso']})",
                        outcome["classes"],
                    ))
                elif st == "status_only":
                    root.after(0, lambda: finish_classes(
                        f"Today's Classes ({outcome['date_iso']})",
                        f"Account · {username}",
                        outcome["classes"],
                    ))
                else:
                    msg = outcome.get("message") or "Ensure you are connected to Student / Student-5G Wi-Fi in class."
                    needs_pin = any(k in msg.lower() for k in ("code", "pin", "验证码", "签到码", "口令"))
                    root.after(0, lambda m=msg, p=needs_pin: finish_error("Sign-In Failed", m, ask_pin=p))
            except AuthError as exc:
                root.after(0, lambda e=str(exc): finish_error("CAS Login Rejected", e))
            except Exception as exc:
                root.after(0, lambda e=str(exc): finish_error("Connection Error", e))

        threading.Thread(target=worker, daemon=True).start()

    def show_login_screen() -> None:
        clear_content()

        tk.Label(
            card, text="Sign in with XMUM CAS", font=(FONT, 13, "bold"),
            fg=C["TEXT"], bg=C["SURFACE"], anchor="w",
        ).pack(fill="x")
        tk.Label(
            card, text="Saved locally on this device only — never sent anywhere else.",
            font=(FONT, 9), fg=C["MUTED"], bg=C["SURFACE"], anchor="w", wraplength=370, justify="left",
        ).pack(fill="x", pady=(3, 14))

        tk.Label(card, text="Student ID", font=(FONT, 10, "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w").pack(fill="x")
        ent_user = StyledEntry(card, placeholder="CST2309001")
        ent_user.pack(fill="x", pady=(4, 12))

        tk.Label(card, text="CAS Password", font=(FONT, 10, "bold"), fg=C["TEXT"], bg=C["SURFACE"], anchor="w").pack(fill="x")
        err_var = tk.StringVar(value="")

        def on_save() -> None:
            u = ent_user.get_value().strip().upper()
            p = ent_pass.get_value()
            if not u or not p:
                err_var.set("Both Student ID and password are required.")
                return
            save_credentials(u, p)
            show_status_screen()

        ent_pass = StyledEntry(card, placeholder="Enter CAS password", is_password=True, on_submit=on_save)
        ent_pass.pack(fill="x", pady=(4, 6))

        tk.Label(card, textvariable=err_var, font=(FONT, 9), fg=C["DANGER_FG"], bg=C["SURFACE"], anchor="w").pack(fill="x", pady=(2, 8))

        RoundedButton(
            card, text="Save & Check In", command=on_save,
            variant="primary", width=376, height=40, radius=9, font_size=11,
            bg_parent=C["SURFACE"],
        ).pack(fill="x", pady=(4, 10))

        tk.Label(
            card,
            text="Optional Room-AP Sync shares only anonymous classroom + Wi-Fi BSSID (never your ID/password). Toggle off anytime via Sync APs.",
            font=(FONT, 8), fg=C["SUBTLE"], bg=C["SURFACE"], anchor="w", wraplength=372, justify="left",
        ).pack(fill="x")

        ent_user.entry.focus_set()

    # Non-blocking background update check
    def check_updates_bg() -> None:
        info = check_for_update(current_version=__version__)
        if info and root.winfo_exists():
            root.after(0, lambda i=info: show_update_banner(i))

    threading.Thread(target=check_updates_bg, daemon=True).start()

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
    parser.add_argument("--no-wifi-refresh", action="store_true", help="Do not force Wi-Fi AP re-association before check-in")
    parser.add_argument("--no-ap-sync", action="store_true", help="Do not sync anonymous Room-AP BSSIDs with community VPS")
    parser.add_argument("--watch", action="store_true", help="Watch schedule in read-only mode and notify when attendance opens")
    args = parser.parse_args(argv)

    if args.cli or args.watch:
        return run_cli(args)

    try:
        return run_gui(args)
    except Exception:
        return run_cli(args)
