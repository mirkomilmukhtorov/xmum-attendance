"""Native macOS menu bar status icon (NSStatusBar) using pure stdlib ctypes + AppKit."""
from __future__ import annotations

import ctypes
import sys
from typing import Any, Callable, List, Optional


class MacStatusTray:
    """Manage a native macOS NSStatusItem menu bar icon inside Tkinter's Cocoa runloop."""

    def __init__(
        self,
        root: Any,
        *,
        on_open: Callable[[], None],
        on_checkin: Callable[[], None],
        on_toggle_watch: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._root = root
        self._active = False
        self._refs: List[Any] = []
        self._status_bar: Any = None
        self._status_item: Any = None
        self._menu_status: Any = None
        self._menu_watch: Any = None
        self._current_symbol: str = ""

        if sys.platform != "darwin":
            return

        try:
            objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
            ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")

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

            self._objc = objc
            self._msg_void = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            self._msg_cstr = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(("objc_msgSend", objc))
            self._msg_obj = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            self._msg_obj2 = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            self._msg_obj3 = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", objc))
            self._msg_dbl = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_double)(("objc_msgSend", objc))
            self._msg_bool = ctypes.PYFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool)(("objc_msgSend", objc))

            self._setup(on_open=on_open, on_checkin=on_checkin, on_toggle_watch=on_toggle_watch, on_quit=on_quit)
            self._active = True
        except Exception:
            self._active = False

    def _sel(self, name: bytes) -> Any:
        return self._objc.sel_registerName(name)

    def _nsstr(self, text: str) -> Any:
        cls = self._objc.objc_getClass(b"NSString")
        return self._msg_cstr(cls, self._sel(b"stringWithUTF8String:"), str(text).encode("utf-8"))

    def _dispatch(self, fn: Callable[[], None]) -> None:
        try:
            if self._root.winfo_exists():
                self._root.after(0, fn)
        except Exception:
            pass

    def _apply_symbol(self, symbol_name: str) -> None:
        if not self._status_item or symbol_name == self._current_symbol:
            return
        btn = self._msg_void(self._status_item, self._sel(b"button"))
        if not btn:
            return
        ns_image = self._objc.objc_getClass(b"NSImage")
        img = self._msg_obj2(
            ns_image,
            self._sel(b"imageWithSystemSymbolName:accessibilityDescription:"),
            self._nsstr(symbol_name),
            self._nsstr("XMUM Attendance"),
        )
        if img:
            self._msg_bool(img, self._sel(b"setTemplate:"), True)
            self._msg_obj(btn, self._sel(b"setImage:"), img)
            self._msg_obj(btn, self._sel(b"setTitle:"), self._nsstr(""))
        else:
            self._msg_obj(btn, self._sel(b"setTitle:"), self._nsstr("XMUM"))
        self._current_symbol = symbol_name

    def _setup(
        self,
        *,
        on_open: Callable[[], None],
        on_checkin: Callable[[], None],
        on_toggle_watch: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        ns_sb = self._objc.objc_getClass(b"NSStatusBar")
        self._status_bar = self._msg_void(ns_sb, self._sel(b"systemStatusBar"))
        self._status_item = self._msg_dbl(self._status_bar, self._sel(b"statusItemWithLength:"), -1.0)
        self._msg_void(self._status_item, self._sel(b"retain"))

        self._apply_symbol("checkmark.circle")
        btn = self._msg_void(self._status_item, self._sel(b"button"))
        if btn:
            self._msg_obj(btn, self._sel(b"setToolTip:"), self._nsstr("XMUM Attendance"))

        cls_name = f"XMUMAttendanceStatusTarget_{id(self):x}".encode("ascii")
        cls = self._objc.objc_getClass(cls_name)
        cb_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        actions = {
            b"onOpen:": on_open,
            b"onCheckIn:": on_checkin,
            b"onToggleWatch:": on_toggle_watch,
            b"onQuit:": on_quit,
        }
        if not cls:
            cls = self._objc.objc_allocateClassPair(self._objc.objc_getClass(b"NSObject"), cls_name, 0)
            for sel_b, fn in actions.items():
                cb = cb_type(lambda _self, _cmd, _sender, f=fn: self._dispatch(f))
                self._refs.append(cb)
                self._objc.class_addMethod(cls, self._sel(sel_b), cb, b"v@:@")
            self._objc.objc_registerClassPair(cls)

        target = self._msg_void(self._msg_void(cls, self._sel(b"alloc")), self._sel(b"init"))
        self._refs.append(target)

        ns_menu = self._objc.objc_getClass(b"NSMenu")
        ns_item = self._objc.objc_getClass(b"NSMenuItem")
        menu = self._msg_void(self._msg_void(ns_menu, self._sel(b"alloc")), self._sel(b"init"))
        self._msg_bool(menu, self._sel(b"setAutoenablesItems:"), False)
        self._refs.append(menu)

        def add_item(title: str, sel_name: Optional[bytes], enabled: bool = True) -> Any:
            sel_ptr = self._sel(sel_name) if sel_name else None
            item = self._msg_obj3(
                self._msg_void(ns_item, self._sel(b"alloc")),
                self._sel(b"initWithTitle:action:keyEquivalent:"),
                self._nsstr(title),
                sel_ptr,
                self._nsstr(""),
            )
            if sel_ptr is not None:
                self._msg_obj(item, self._sel(b"setTarget:"), target)
            self._msg_bool(item, self._sel(b"setEnabled:"), enabled)
            self._msg_obj(menu, self._sel(b"addItem:"), item)
            self._refs.append(item)
            return item

        self._menu_status = add_item("XMUM Attendance", None, enabled=False)
        self._msg_obj(menu, self._sel(b"addItem:"), self._msg_void(ns_item, self._sel(b"separatorItem")))
        add_item("Open Attendance", b"onOpen:")
        add_item("Check In Now", b"onCheckIn:")
        self._menu_watch = add_item("Watch: OFF", b"onToggleWatch:")
        self._msg_obj(menu, self._sel(b"addItem:"), self._msg_void(ns_item, self._sel(b"separatorItem")))
        add_item("Quit", b"onQuit:")

        self._msg_obj(self._status_item, self._sel(b"setMenu:"), menu)

    def set_status(self, text: str, *, symbol: Optional[str] = None) -> None:
        if not self._active:
            return
        try:
            if self._menu_status:
                self._msg_obj(self._menu_status, self._sel(b"setTitle:"), self._nsstr(text))
            btn = self._msg_void(self._status_item, self._sel(b"button"))
            if btn:
                self._msg_obj(btn, self._sel(b"setToolTip:"), self._nsstr(f"XMUM Attendance — {text}"))
            if symbol:
                self._apply_symbol(symbol)
        except Exception:
            pass

    def set_watch_state(self, enabled: bool) -> None:
        if not self._active or not self._menu_watch:
            return
        try:
            label = "Watch: ON (Pause)" if enabled else "Watch: OFF (Enable)"
            self._msg_obj(self._menu_watch, self._sel(b"setTitle:"), self._nsstr(label))
        except Exception:
            pass

    def destroy(self) -> None:
        if not self._active:
            return
        self._active = False
        try:
            if self._status_bar and self._status_item:
                self._msg_obj(self._status_bar, self._sel(b"removeStatusItem:"), self._status_item)
        except Exception:
            pass
        self._status_item = None
        self._refs.clear()
