"""ChatAGY Connector desktop entrypoint (PyWebView + Edge WebView2)."""

from __future__ import annotations

import io
import os
import sys
import threading


class _NullStream(io.TextIOBase):
    def write(self, s):
        return len(s) if s else 0

    def flush(self):
        pass

    def isatty(self):
        return False


if sys.stdout is None:
    sys.stdout = _NullStream()
if sys.stderr is None:
    sys.stderr = _NullStream()

import webview

from app import paths, settings
from app.controller import AppController
from app.tray import TrayManager


def main() -> int:
    _mutex = None
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            _mutex = kernel32.CreateMutexW(None, False, "Local\\ChatAGYConnectorMutex")
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                return 0
        except Exception:
            pass

    paths.data_dir()
    cfg = settings.load_config()
    ctrl = AppController()

    ui_index = paths.ui_dir() / "index.html"
    if not ui_index.is_file():
        raise FileNotFoundError(f"UI tidak ditemukan: {ui_index}")

    exiting = threading.Event()
    tray: TrayManager | None = None

    def show_window():
        try:
            window.restore()
            window.show()
        except Exception:
            pass

    def quit_app():
        exiting.set()
        if tray:
            tray.stop()
        ctrl.shutdown()
        try:
            window.destroy()
        except Exception:
            os._exit(0)

    def on_closing():
        if not exiting.is_set() and settings.load_config().minimize_to_tray and tray and tray._icon:
            try:
                window.hide()
            except Exception:
                pass
            return False
        if tray:
            tray.stop()
        ctrl.shutdown()
        return True

    bg_color = "#141716" if cfg.theme == "dark" else "#F6F5F2"
    window = webview.create_window(
        title="ChatAGY Connector",
        url=ui_index.as_uri(),
        js_api=ctrl,
        width=980,
        height=720,
        min_size=(780, 560),
        background_color=bg_color,
        text_select=True,
    )
    ctrl.set_window(window)
    window.events.closing += on_closing

    if cfg.minimize_to_tray:
        tray = TrayManager(on_show=show_window, on_quit=quit_app)
        tray.start()

    if cfg.auto_start_server:
        threading.Thread(target=ctrl.start_stack, daemon=True).start()

    webview.start(debug=("--debug" in sys.argv))
    ctrl.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
