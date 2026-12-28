import logging
import threading

import pystray
from PIL import Image
from pystray import Menu as menu
from pystray import MenuItem as item

from app.config import APP_NAME, ICON_PATH
from app.runtime_status import format_status_title, format_tray_status

log = logging.getLogger(__name__)
TRAY_BASE_TITLE = "Clipboard History (Ctrl+Shift+V)"


class TrayIcon:
    def __init__(
        self,
        on_show_popup,
        on_toggle_autostart,
        on_quit,
        is_autostart_enabled,
        on_toggle_recording_pause=None,
        is_recording_paused=None,
        on_lost=None,
    ):
        self.on_show_popup = on_show_popup
        self.on_quit = on_quit
        self.on_lost = on_lost or (lambda icon: self.on_quit())
        self.on_toggle_autostart = on_toggle_autostart
        self.is_autostart_enabled = is_autostart_enabled
        self.on_toggle_recording_pause = on_toggle_recording_pause or (lambda: False)
        self.is_recording_paused = is_recording_paused or (lambda: False)
        self.icon = None
        self._status_snapshot = ()
        self._recording_paused = False

    def _toggle_autostart(self):
        if self.on_toggle_autostart() is False:
            log.warning("Failed to toggle autostart")

    def _toggle_recording_pause(self):
        try:
            result = self.on_toggle_recording_pause()
            if isinstance(result, bool):
                self._recording_paused = result
            else:
                self._recording_paused = self.is_recording_paused()
        except Exception:
            log.warning("Failed to toggle recording pause", exc_info=True)
            self._recording_paused = self.is_recording_paused()
        self._refresh_icon()

    def set_status_snapshot(self, snapshot, recording_paused=False):
        self._status_snapshot = tuple(snapshot)
        self._recording_paused = bool(recording_paused)
        self._refresh_icon()

    def _refresh_icon(self):
        if not self.icon:
            return
        self.icon.title = self._build_title()
        if hasattr(self.icon, "update_menu"):
            self.icon.update_menu()

    def _build_title(self):
        if not self._status_snapshot and not self._recording_paused:
            return TRAY_BASE_TITLE
        return (
            f"{TRAY_BASE_TITLE} - "
            f"{format_status_title(self._status_snapshot, self._recording_paused)}"
        )

    def _status_menu_text(self):
        return format_tray_status(self._status_snapshot, self._recording_paused)

    def _has_status_message(self, _item=None):
        return bool(self._status_snapshot) or self._recording_paused

    def notify(self, message):
        if not self.icon:
            log.warning("Tray notification dropped (no icon): %s", message)
            return
        try:
            self.icon.notify(message, "Clipboard History")
        except Exception:
            log.warning("Tray notification unavailable", exc_info=True)

    @staticmethod
    def _load_icon():
        with Image.open(ICON_PATH, formats=("PNG",)) as image:
            return image.copy()

    def start(self):
        if self.icon:
            return
        try:
            image = self._load_icon()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            from app.create_icon import render_icon

            log.warning("Using in-memory fallback for unavailable tray icon")
            image = render_icon()
        self.icon = pystray.Icon(
            APP_NAME,
            icon=image,
            title=self._build_title(),
            menu=menu(
                item("Show History", lambda icon, mi: self.on_show_popup(), default=True),
                item(
                    self._status_menu_text,
                    None,
                    visible=self._has_status_message,
                    enabled=False,
                ),
                item(
                    "Pause recording",
                    lambda icon, mi: self._toggle_recording_pause(),
                    checked=lambda mi: self.is_recording_paused(),
                ),
                item(
                    "Start with Windows",
                    lambda icon, mi: self._toggle_autostart(),
                    checked=lambda mi: self.is_autostart_enabled(),
                ),
                pystray.Menu.SEPARATOR,
                item("Quit", lambda icon, mi: self.on_quit()),
            )
        )
        threading.Thread(target=self._run, args=(self.icon,), daemon=True).start()

    def _run(self, icon):
        # pystray runs setup on a separate thread. A failed setup can leave
        # the message loop alive without a visible icon.
        failed = threading.Event()

        def setup(worker):
            if self.icon is not worker:
                worker.stop()
                return
            try:
                worker.visible = True
            except Exception:
                failed.set()
                log.exception("Tray icon could not be shown")
                self.on_lost(worker)

        try:
            icon.run(setup=setup)
        except Exception:
            log.exception("Tray event loop failed")
        finally:
            if self.icon is icon and not failed.is_set():
                self.on_lost(icon)

    def stop(self):
        icon, self.icon = self.icon, None
        if icon:
            try:
                icon.stop()
            except Exception:
                log.debug("Error stopping tray icon", exc_info=True)
