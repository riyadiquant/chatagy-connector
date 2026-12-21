"""Windows system tray integration using ChatAGY Connector's custom icon."""

from __future__ import annotations

import threading
from typing import Callable

from app import paths


def create_tray_image():
    from PIL import Image

    for cand in (
        paths.resource_dir() / "app" / "ui" / "app_icon.png",
        paths.resource_dir() / "vendor" / "app_icon.png",
        paths.app_base_dir() / "vendor" / "app_icon.png",
    ):
        if cand.is_file():
            try:
                return Image.open(cand).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
            except Exception:
                pass

    # Fallback geometric mark if icon asset is missing
    from PIL import ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(21, 52, 50, 255))
    d.ellipse((22, 22, 42, 42), fill=(77, 184, 176, 255))
    d.ellipse((28, 28, 36, 36), fill=(242, 184, 76, 255))
    return img


class TrayManager:
    def __init__(self, on_show: Callable[[], None], on_quit: Callable[[], None]):
        self._on_show = on_show
        self._on_quit = on_quit
        self._icon = None

    def start(self) -> None:
        try:
            import pystray

            menu = pystray.Menu(
                pystray.MenuItem("Buka ChatAGY Connector", lambda icon, item: self._on_show(), default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Keluar", lambda icon, item: self._on_quit()),
            )
            self._icon = pystray.Icon("chatagy-connector", create_tray_image(), "ChatAGY Connector", menu)
            threading.Thread(target=self._icon.run, name="chatagy-tray", daemon=True).start()
        except Exception:
            self._icon = None

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
