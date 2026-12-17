"""Native Windows 10/11 Edge WebView2 desktop host via optional pywebview (falls back cleanly to Tk)."""
from __future__ import annotations

import sys
from typing import Any, Optional

from .desktop_bridge import DesktopBridgeServer, DesktopController


def run_windows_webview(args: Any) -> Optional[int]:
    """Launch XMUM Attendance in native Edge WebView2 if pywebview is available, else return None."""
    if sys.platform != "win32":
        return None
    try:
        import webview  # type: ignore
    except Exception:
        return None

    win_holder: list[Any] = [None]

    def on_quit() -> None:
        w = win_holder[0]
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def on_restore_window() -> None:
        w = win_holder[0]
        if w is not None:
            try:
                w.restore()
            except Exception:
                pass
            try:
                w.show()
            except Exception:
                pass

    controller = DesktopController(
        args,
        on_restore_window=on_restore_window,
        on_quit=on_quit,
    )
    bridge = DesktopBridgeServer(controller)
    url = bridge.start()
    win_h = 612 + (58 if controller.hud_enabled else 0)

    try:
        window = webview.create_window(
            "XMUM Attendance",
            url=url,
            width=520,
            height=win_h,
            resizable=False,
            background_color="#F5F5F7",
            text_select=True,
        )
        win_holder[0] = window

        started = [False]

        def _on_loaded() -> None:
            if started[0]:
                return
            started[0] = True
            controller.start()

        window.events.loaded += _on_loaded
        webview.start(gui="edgechromium", debug=False)
        return 0
    finally:
        bridge.stop()
