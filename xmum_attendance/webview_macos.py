"""Pure-stdlib native macOS NSWindow + WKWebView + NSStatusBar desktop host (zero pip dependencies)."""
from __future__ import annotations

import ctypes
import itertools
import queue
import sys
from typing import Any, Callable, List, Optional

from .desktop_bridge import DesktopBridgeServer, DesktopController, _resource_path

_CLASS_SEQ = itertools.count(1)


class _NSPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _NSSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _NSRect(ctypes.Structure):
    _fields_ = [("origin", _NSPoint), ("size", _NSSize)]


def run_macos_webview(args: Any) -> int:
    """Launch XMUM Attendance inside a native macOS 2x Retina WKWebView window."""
    if sys.platform != "darwin":
        raise RuntimeError("macOS WebView host requires darwin")

    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
    ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
    ctypes.cdll.LoadLibrary("/System/Library/Frameworks/WebKit.framework/WebKit")

    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_allocateClassPair.restype = ctypes.c_void_p
    objc.objc_allocateClassPair.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    objc.class_addMethod.restype = ctypes.c_bool
    objc.class_addMethod.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
    objc.objc_registerClassPair.restype = None
    objc.objc_registerClassPair.argtypes = [ctypes.c_void_p]

    msg_void = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_none = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_ret_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_ret_cstr = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_cstr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(("objc_msgSend", objc))
    msg_obj = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_obj2 = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_obj3 = ctypes.CFUNCTYPE(
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
    )(("objc_msgSend", objc))
    msg_bool = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
    msg_long = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
    msg_ret_ulong = ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
    msg_long_ret_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(("objc_msgSend", objc))
    msg_dbl = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_double)(("objc_msgSend", objc))
    msg_rgba = ctypes.CFUNCTYPE(
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_double,
    )(("objc_msgSend", objc))
    msg_win_init = ctypes.CFUNCTYPE(
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        _NSRect, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_bool,
    )(("objc_msgSend", objc))
    msg_rect_obj = ctypes.CFUNCTYPE(
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, _NSRect, ctypes.c_void_p
    )(("objc_msgSend", objc))
    msg_perform_main = ctypes.CFUNCTYPE(
        None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool
    )(("objc_msgSend", objc))
    msg_num_bool = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))
    msg_event = ctypes.CFUNCTYPE(
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_ulong,
        _NSPoint,
        ctypes.c_ulong,
        ctypes.c_double,
        ctypes.c_long,
        ctypes.c_void_p,
        ctypes.c_short,
        ctypes.c_long,
        ctypes.c_long,
    )(("objc_msgSend", objc))

    def sel(name: bytes) -> Any:
        return objc.sel_registerName(name)

    def cls(name: bytes) -> Any:
        return objc.objc_getClass(name)

    def nsstr(text: str) -> Any:
        return msg_cstr(cls(b"NSString"), sel(b"stringWithUTF8String:"), str(text).encode("utf-8"))

    refs: List[Any] = []
    main_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
    cleaned_up = [False]
    window_ref: List[Any] = [None]
    ucc_ref: List[Any] = [None]
    quit_item_ref: List[Any] = [None]
    status_bar_ref: List[Any] = [None]
    status_item_ref: List[Any] = [None]
    menu_status_ref: List[Any] = [None]
    menu_next_ref: List[Any] = [None]
    menu_stats_ref: List[Any] = [None]
    current_symbol = [""]
    bridge_ref: List[Optional[DesktopBridgeServer]] = [None]

    nsapp = msg_void(cls(b"NSApplication"), sel(b"sharedApplication"))
    msg_long_ret_bool(nsapp, sel(b"setActivationPolicy:"), 0)  # NSApplicationActivationPolicyRegular

    # Set crisp app icon on Dock/Cmd-Tab
    for rel in ("assets/icon.png", "assets/icon-180.png"):
        icon_p = _resource_path(rel)
        if icon_p.is_file():
            img = msg_obj(msg_void(cls(b"NSImage"), sel(b"alloc")), sel(b"initWithContentsOfFile:"), nsstr(str(icon_p)))
            if img:
                msg_obj(nsapp, sel(b"setApplicationIconImage:"), img)
                refs.append(img)
                break

    def cleanup_once() -> None:
        if cleaned_up[0]:
            return
        cleaned_up[0] = True
        try:
            ucc = ucc_ref[0]
            if ucc:
                msg_obj(ucc, sel(b"removeScriptMessageHandlerForName:"), nsstr("xmum"))
            ucc_ref[0] = None
        except Exception:
            pass
        try:
            w = window_ref[0]
            if w:
                msg_obj(w, sel(b"setDelegate:"), None)
                msg_obj(w, sel(b"orderOut:"), None)
                msg_none(w, sel(b"close"))
            window_ref[0] = None
        except Exception:
            pass
        try:
            qi = quit_item_ref[0]
            if qi:
                msg_obj(qi, sel(b"setTarget:"), None)
            quit_item_ref[0] = None
        except Exception:
            pass
        try:
            sb = status_bar_ref[0]
            si = status_item_ref[0]
            if si:
                msg_obj(si, sel(b"setMenu:"), None)
            if sb and si:
                msg_obj(sb, sel(b"removeStatusItem:"), si)
            status_item_ref[0] = None
        except Exception:
            pass
        try:
            msg_obj(nsapp, sel(b"setDelegate:"), None)
        except Exception:
            pass
        br = bridge_ref[0]
        if br is not None:
            try:
                br.stop()
            except Exception:
                pass

    def stop_runloop() -> None:
        cleanup_once()
        msg_obj(nsapp, sel(b"stop:"), None)
        # Post a dummy application-defined event so [NSApp run] exits immediately.
        try:
            evt = msg_event(
                cls(b"NSEvent"),
                sel(b"otherEventWithType:location:modifierFlags:timestamp:windowNumber:context:subtype:data1:data2:"),
                15,  # NSEventTypeApplicationDefined
                _NSPoint(0.0, 0.0),
                0,
                0.0,
                0,
                None,
                0,
                0,
                0,
            )
            if evt:
                msg_obj2(nsapp, sel(b"postEvent:atStart:"), evt, ctypes.c_void_p(1))
        except Exception:
            pass

    def apply_window_appearance_bg(win_obj: Any = None) -> None:
        w = win_obj or window_ref[0]
        if not w:
            return
        is_dark = False
        try:
            app_appearance = msg_void(nsapp, sel(b"effectiveAppearance"))
            if app_appearance:
                name_obj = msg_void(app_appearance, sel(b"name"))
                if name_obj:
                    raw_name = msg_ret_cstr(name_obj, sel(b"UTF8String"))
                    if raw_name and b"Dark" in raw_name:
                        is_dark = True
        except Exception:
            is_dark = False
        if is_dark:
            bg_c = msg_rgba(cls(b"NSColor"), sel(b"colorWithSRGBRed:green:blue:alpha:"), 0.0, 0.0, 0.0, 1.0)
        else:
            bg_c = msg_rgba(
                cls(b"NSColor"),
                sel(b"colorWithSRGBRed:green:blue:alpha:"),
                0xF5 / 255.0,
                0xF5 / 255.0,
                0xF7 / 255.0,
                1.0,
            )
        msg_obj(w, sel(b"setBackgroundColor:"), bg_c)

    def restore_window_main() -> None:
        w = window_ref[0]
        if w:
            try:
                if msg_ret_bool(w, sel(b"isMiniaturized")):
                    msg_obj(w, sel(b"deminiaturize:"), None)
            except Exception:
                pass
            apply_window_appearance_bg(w)
            msg_obj(w, sel(b"makeKeyAndOrderFront:"), None)
            msg_bool(nsapp, sel(b"activateIgnoringOtherApps:"), True)
            ctrl = controller_ref[0]
            if ctrl is not None:
                ctrl.set_window_visible(True)

    def apply_tray_status_main(text: str, symbol: str) -> None:
        si = status_item_ref[0]
        if not si:
            return
        try:
            if menu_status_ref[0]:
                msg_obj(menu_status_ref[0], sel(b"setTitle:"), nsstr(text))
            btn = msg_void(si, sel(b"button"))
            if btn:
                msg_obj(btn, sel(b"setToolTip:"), nsstr(f"XMUM Attendance — {text}"))
                if symbol and symbol != current_symbol[0]:
                    img = msg_obj2(
                        cls(b"NSImage"),
                        sel(b"imageWithSystemSymbolName:accessibilityDescription:"),
                        nsstr(symbol),
                        nsstr("XMUM Attendance"),
                    )
                    if img:
                        msg_bool(img, sel(b"setTemplate:"), True)
                        msg_obj(btn, sel(b"setImage:"), img)
                        msg_obj(btn, sel(b"setTitle:"), nsstr(""))
                        current_symbol[0] = symbol
        except Exception:
            pass

    def apply_tray_details_main(details: Any) -> None:
        if not isinstance(details, dict):
            return
        try:
            next_txt = str(details.get("nextClass") or "").strip()
            stats_txt = str(details.get("statsSummary") or "").strip()
            if menu_next_ref[0]:
                if next_txt:
                    msg_obj(menu_next_ref[0], sel(b"setTitle:"), nsstr(next_txt))
                    msg_bool(menu_next_ref[0], sel(b"setHidden:"), False)
                else:
                    msg_bool(menu_next_ref[0], sel(b"setHidden:"), True)
            if menu_stats_ref[0]:
                if stats_txt:
                    msg_obj(menu_stats_ref[0], sel(b"setTitle:"), nsstr(stats_txt))
                    msg_bool(menu_stats_ref[0], sel(b"setHidden:"), False)
                else:
                    msg_bool(menu_stats_ref[0], sel(b"setHidden:"), True)
            si = status_item_ref[0]
            if si:
                btn = msg_void(si, sel(b"button"))
                if btn:
                    tip_parts = [p for p in (str(details.get("status") or ""), next_txt, stats_txt) if p]
                    if tip_parts:
                        msg_obj(btn, sel(b"setToolTip:"), nsstr("XMUM Attendance\n" + "\n".join(tip_parts)))
        except Exception:
            pass

    # Main-thread delegate & script-message handler
    del_cls_name = f"XMUMAttendanceWebHost_{next(_CLASS_SEQ)}".encode("ascii")
    del_cls = objc.objc_allocateClassPair(cls(b"NSObject"), del_cls_name, 0)

    cb_v_obj = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    cb_v_obj2 = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    cb_b_obj_b = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)
    cb_b_obj = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

    controller_ref: List[Optional[DesktopController]] = [None]

    def _drain_queue(_self: Any, _cmd: Any, _arg: Any) -> None:
        while True:
            try:
                fn = main_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass

    def _window_will_close(_self: Any, _cmd: Any, _notif: Any) -> None:
        stop_runloop()

    def _window_did_miniaturize(_self: Any, _cmd: Any, _notif: Any) -> None:
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.set_window_visible(False)

    def _window_did_deminiaturize(_self: Any, _cmd: Any, _notif: Any) -> None:
        apply_window_appearance_bg()
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.set_window_visible(True)

    def _window_did_become_key(_self: Any, _cmd: Any, _notif: Any) -> None:
        apply_window_appearance_bg()

    def _app_did_hide(_self: Any, _cmd: Any, _notif: Any) -> None:
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.set_window_visible(False)

    def _app_did_unhide(_self: Any, _cmd: Any, _notif: Any) -> None:
        apply_window_appearance_bg()
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.set_window_visible(True)

    def _app_will_terminate(_self: Any, _cmd: Any, _notif: Any) -> None:
        cleanup_once()

    def _app_should_terminate_after_last(_self: Any, _cmd: Any, _sender: Any) -> bool:
        return True

    def _app_reopen(_self: Any, _cmd: Any, _sender: Any, _has_visible: bool) -> bool:
        restore_window_main()
        return True

    def _did_receive_script_msg(_self: Any, _cmd: Any, _ucc: Any, _msg: Any) -> None:
        # Synchronously called on the main thread during mousedown on the header drag strip.
        w = window_ref[0]
        if not w:
            return
        evt = msg_void(nsapp, sel(b"currentEvent"))
        # NSEventTypeLeftMouseDown == 1; AppKit throws if called with any other event type.
        if evt and msg_ret_ulong(evt, sel(b"type")) == 1:
            msg_obj(w, sel(b"performWindowDragWithEvent:"), evt)

    def _tray_open(_self: Any, _cmd: Any, _sender: Any) -> None:
        restore_window_main()

    def _tray_checkin(_self: Any, _cmd: Any, _sender: Any) -> None:
        restore_window_main()
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.start_checkin()

    def _tray_stats(_self: Any, _cmd: Any, _sender: Any) -> None:
        restore_window_main()
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.load_attendance_stats(force_refresh=False)

    def _tray_week(_self: Any, _cmd: Any, _sender: Any) -> None:
        restore_window_main()
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.load_week(week_offset=0, force_refresh=False)

    def _tray_portal(_self: Any, _cmd: Any, _sender: Any) -> None:
        ctrl = controller_ref[0]
        if ctrl is not None:
            ctrl.handle_action({"action": "open_portal"})

    def _tray_quit(_self: Any, _cmd: Any, _sender: Any) -> None:
        stop_runloop()

    methods = [
        (b"drainQueue:", cb_v_obj(_drain_queue), b"v@:@"),
        (b"windowWillClose:", cb_v_obj(_window_will_close), b"v@:@"),
        (b"windowDidMiniaturize:", cb_v_obj(_window_did_miniaturize), b"v@:@"),
        (b"windowDidDeminiaturize:", cb_v_obj(_window_did_deminiaturize), b"v@:@"),
        (b"windowDidBecomeKey:", cb_v_obj(_window_did_become_key), b"v@:@"),
        (b"applicationDidHide:", cb_v_obj(_app_did_hide), b"v@:@"),
        (b"applicationDidUnhide:", cb_v_obj(_app_did_unhide), b"v@:@"),
        (b"applicationWillTerminate:", cb_v_obj(_app_will_terminate), b"v@:@"),
        (b"applicationShouldTerminateAfterLastWindowClosed:", cb_b_obj(_app_should_terminate_after_last), b"B@:@"),
        (b"applicationShouldHandleReopen:hasVisibleWindows:", cb_b_obj_b(_app_reopen), b"B@:@B"),
        (b"userContentController:didReceiveScriptMessage:", cb_v_obj2(_did_receive_script_msg), b"v@:@@"),
        (b"onTrayOpen:", cb_v_obj(_tray_open), b"v@:@"),
        (b"onTrayCheckIn:", cb_v_obj(_tray_checkin), b"v@:@"),
        (b"onTrayStats:", cb_v_obj(_tray_stats), b"v@:@"),
        (b"onTrayWeek:", cb_v_obj(_tray_week), b"v@:@"),
        (b"onTrayPortal:", cb_v_obj(_tray_portal), b"v@:@"),
        (b"onTrayQuit:", cb_v_obj(_tray_quit), b"v@:@"),
    ]
    for s_name, cb, sig in methods:
        refs.append(cb)
        objc.class_addMethod(del_cls, sel(s_name), cb, sig)
    objc.objc_registerClassPair(del_cls)

    delegate = msg_void(msg_void(del_cls, sel(b"alloc")), sel(b"init"))
    refs.append(delegate)
    msg_obj(nsapp, sel(b"setDelegate:"), delegate)

    def dispatch_main(fn: Callable[[], None]) -> None:
        if cleaned_up[0]:
            return
        main_queue.put(fn)
        msg_perform_main(delegate, sel(b"performSelectorOnMainThread:withObject:waitUntilDone:"), sel(b"drainQueue:"), None, False)

    # Standard Application & Edit menus so Cmd+C/V/X/A/Z/Q work inside WKWebView inputs
    main_menu = msg_void(msg_void(cls(b"NSMenu"), sel(b"alloc")), sel(b"init"))
    refs.append(main_menu)

    def make_menu_item(title: str, action_sel: Optional[bytes], key: str, target: Any = None) -> Any:
        it = msg_obj3(
            msg_void(cls(b"NSMenuItem"), sel(b"alloc")),
            sel(b"initWithTitle:action:keyEquivalent:"),
            nsstr(title),
            sel(action_sel) if action_sel else None,
            nsstr(key),
        )
        if target is not None:
            msg_obj(it, sel(b"setTarget:"), target)
        refs.append(it)
        return it

    app_menu_item = make_menu_item("", None, "")
    app_submenu = msg_obj(msg_void(cls(b"NSMenu"), sel(b"alloc")), sel(b"initWithTitle:"), nsstr("XMUM Attendance"))
    refs.append(app_submenu)
    quit_item = make_menu_item("Quit XMUM Attendance", b"onTrayQuit:", "q", target=delegate)
    quit_item_ref[0] = quit_item
    msg_obj(app_submenu, sel(b"addItem:"), quit_item)
    msg_obj(app_menu_item, sel(b"setSubmenu:"), app_submenu)
    msg_obj(main_menu, sel(b"addItem:"), app_menu_item)

    edit_menu_item = make_menu_item("Edit", None, "")
    edit_submenu = msg_obj(msg_void(cls(b"NSMenu"), sel(b"alloc")), sel(b"initWithTitle:"), nsstr("Edit"))
    refs.append(edit_submenu)
    for title, act, key in (
        ("Undo", b"undo:", "z"),
        ("Cut", b"cut:", "x"),
        ("Copy", b"copy:", "c"),
        ("Paste", b"paste:", "v"),
        ("Select All", b"selectAll:", "a"),
    ):
        msg_obj(edit_submenu, sel(b"addItem:"), make_menu_item(title, act, key))
    msg_obj(edit_menu_item, sel(b"setSubmenu:"), edit_submenu)
    msg_obj(main_menu, sel(b"addItem:"), edit_menu_item)
    msg_obj(nsapp, sel(b"setMainMenu:"), main_menu)

    try:
        # Native macOS menu bar tray icon (NSStatusItem)
        try:
            sb = msg_void(cls(b"NSStatusBar"), sel(b"systemStatusBar"))
            si = msg_dbl(sb, sel(b"statusItemWithLength:"), -1.0)
            msg_void(si, sel(b"retain"))
            status_bar_ref[0] = sb
            status_item_ref[0] = si

            tray_menu = msg_void(msg_void(cls(b"NSMenu"), sel(b"alloc")), sel(b"init"))
            msg_bool(tray_menu, sel(b"setAutoenablesItems:"), False)
            refs.append(tray_menu)

            status_mi = make_menu_item("XMUM Attendance", None, "")
            msg_bool(status_mi, sel(b"setEnabled:"), False)
            menu_status_ref[0] = status_mi
            msg_obj(tray_menu, sel(b"addItem:"), status_mi)

            next_mi = make_menu_item("", None, "")
            msg_bool(next_mi, sel(b"setEnabled:"), False)
            msg_bool(next_mi, sel(b"setHidden:"), True)
            menu_next_ref[0] = next_mi
            msg_obj(tray_menu, sel(b"addItem:"), next_mi)

            stats_mi = make_menu_item("", b"onTrayStats:", "", target=delegate)
            msg_bool(stats_mi, sel(b"setHidden:"), True)
            menu_stats_ref[0] = stats_mi
            msg_obj(tray_menu, sel(b"addItem:"), stats_mi)

            msg_obj(tray_menu, sel(b"addItem:"), msg_void(cls(b"NSMenuItem"), sel(b"separatorItem")))
            msg_obj(tray_menu, sel(b"addItem:"), make_menu_item("Open Attendance", b"onTrayOpen:", "", target=delegate))
            msg_obj(tray_menu, sel(b"addItem:"), make_menu_item("Check In Now", b"onTrayCheckIn:", "", target=delegate))
            msg_obj(tray_menu, sel(b"addItem:"), make_menu_item("Weekly Timetable", b"onTrayWeek:", "", target=delegate))
            msg_obj(tray_menu, sel(b"addItem:"), make_menu_item("Open Portal", b"onTrayPortal:", "", target=delegate))
            msg_obj(tray_menu, sel(b"addItem:"), msg_void(cls(b"NSMenuItem"), sel(b"separatorItem")))
            msg_obj(tray_menu, sel(b"addItem:"), make_menu_item("Quit", b"onTrayQuit:", "", target=delegate))
            msg_obj(si, sel(b"setMenu:"), tray_menu)
            apply_tray_status_main("XMUM Attendance", "checkmark.circle")
        except Exception:
            pass

        # Start local bridge & controller
        from .room_ap import request_macos_location_access

        controller = DesktopController(
            args,
            on_tray_status=lambda t, s: dispatch_main(lambda txt=t, sym=s: apply_tray_status_main(txt, sym)),
            on_tray_details=lambda d: dispatch_main(lambda snap=dict(d): apply_tray_details_main(snap)),
            on_restore_window=lambda: dispatch_main(restore_window_main),
            on_quit=lambda: dispatch_main(stop_runloop),
            on_request_location=lambda: dispatch_main(request_macos_location_access),
        )
        controller_ref[0] = controller
        bridge = DesktopBridgeServer(controller)
        bridge_ref[0] = bridge
        url_str = bridge.start()
        # Start check-in immediately in parallel with NSWindow + WKWebView creation & HTML load
        controller.start()

        # Window geometry (compact native utility sheet)
        win_w = 500.0
        win_h = 560.0 + (58.0 if controller.hud_enabled else 0.0)
        rect = _NSRect(_NSPoint(0.0, 0.0), _NSSize(win_w, win_h))

        # Seamless Apple FullSizeContentView window tinted #F5F5F7
        style_mask = 1 | 2 | 4 | (1 << 15)  # Titled | Closable | Miniaturizable | FullSizeContentView
        win = msg_win_init(
            msg_void(cls(b"NSWindow"), sel(b"alloc")),
            sel(b"initWithContentRect:styleMask:backing:defer:"),
            rect,
            style_mask,
            2,  # NSBackingStoreBuffered
            False,
        )
        refs.append(win)
        window_ref[0] = win

        msg_obj(win, sel(b"setTitle:"), nsstr("XMUM Attendance"))
        msg_bool(win, sel(b"setTitlebarAppearsTransparent:"), True)
        msg_long(win, sel(b"setTitleVisibility:"), 1)  # NSWindowTitleHidden
        apply_window_appearance_bg(win)
        msg_bool(win, sel(b"setReleasedWhenClosed:"), False)
        msg_obj(win, sel(b"setDelegate:"), delegate)
        msg_none(win, sel(b"center"))

        # WKWebView setup with script message bridge for native header drag
        wk_cfg = msg_void(msg_void(cls(b"WKWebViewConfiguration"), sel(b"alloc")), sel(b"init"))
        refs.append(wk_cfg)
        ucc = msg_void(wk_cfg, sel(b"userContentController"))
        ucc_ref[0] = ucc
        msg_obj2(ucc, sel(b"addScriptMessageHandler:name:"), delegate, nsstr("xmum"))

        webview = msg_rect_obj(
            msg_void(cls(b"WKWebView"), sel(b"alloc")),
            sel(b"initWithFrame:configuration:"),
            rect,
            wk_cfg,
        )
        refs.append(webview)
        ns_no = msg_num_bool(cls(b"NSNumber"), sel(b"numberWithBool:"), False)
        msg_obj2(webview, sel(b"setValue:forKey:"), ns_no, nsstr("drawsBackground"))

        ns_url = msg_obj(cls(b"NSURL"), sel(b"URLWithString:"), nsstr(url_str))
        ns_req = msg_obj(cls(b"NSURLRequest"), sel(b"requestWithURL:"), ns_url)
        msg_obj(webview, sel(b"loadRequest:"), ns_req)
        msg_obj(win, sel(b"setContentView:"), webview)

        restore_window_main()
        msg_none(nsapp, sel(b"run"))
    finally:
        cleanup_once()
    return 0
