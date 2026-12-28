"""
Clipboard History Manager
Global hotkey (Ctrl+Shift+V) to open clipboard history popup.
Runs in system tray with no console window.
"""
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP_DIR)

from app.single_instance import acquire_single_instance, release_single_instance

# Single instance check via Named Mutex
_single_instance = acquire_single_instance()
if _single_instance.already_running:
    release_single_instance(_single_instance.handle)
    sys.exit(0)
if not _single_instance.acquired:
    sys.exit(1)
_single_instance_handle = _single_instance.handle

import ctypes
import ctypes.wintypes
import logging
import tkinter as tk

log = logging.getLogger(__name__)

# Fix GetForegroundWindow to return pointer-sized HWND (not truncated c_int on x64)
ctypes.windll.user32.GetForegroundWindow.restype = ctypes.wintypes.HWND

from app.autostart import is_autostart_enabled, toggle_autostart
from app.clipboard_monitor import ClipboardMonitor
from app.config import (
    DB_PATH,
    LOG_PATH,
    ensure_data_dir,
    load_privacy_settings,
    migrate_legacy_db,
)
from app.database import Database
from app.hotkey_manager import HotkeyManager
from app.logging_setup import configure_logging
from app.paste_engine import PasteEngine
from app.recording_state import RecordingState
from app.runtime_status import RuntimeStatusStore
from app.tray_icon import TrayIcon


class ClipboardHistoryApp:
    def __init__(self):
        ensure_data_dir()
        configure_logging(LOG_PATH)
        migrate_legacy_db()
        try:
            privacy_settings = load_privacy_settings()
        except (OSError, ValueError):
            log.error("Invalid privacy settings; clipboard capture will not start")
            raise
        self.status_store = RuntimeStatusStore()
        self.recording_state = RecordingState()

        self.root = tk.Tk()
        self.root.withdraw()
        self._ui_running = False
        self._stopped = False
        self._tray_retried = False
        self._lost_icon = None

        self.db = None
        self.monitor = None
        self.hotkey = None
        self.tray = None
        self.paste_engine = PasteEngine()
        self.popup = None

        try:
            self.db = Database(DB_PATH, retention_days=privacy_settings["retention_days"])

            self.monitor = ClipboardMonitor(
                on_new_content=self._on_clipboard_change,
                on_status=self._on_component_status,
                should_record=lambda: not self.recording_state.is_paused(),
                excluded_processes=privacy_settings["excluded_processes"],
            )
            self.monitor.start()
            if not self.monitor.wait_ready():
                self._set_runtime_issue(
                    "clipboard_listener",
                    "Clipboard listener unavailable",
                    self.monitor.startup_error_message,
                    self.monitor.startup_error_code,
                )

            self.hotkey = HotkeyManager(on_activate=self._on_hotkey, on_lost=self._on_hotkey_lost)
            self.hotkey.start()

            if not self.hotkey.wait_ready():
                # Do not let a late registration outlive the unavailable status.
                self.hotkey.stop()
                self._set_runtime_issue(
                    "hotkey",
                    "Hotkey unavailable",
                    self.hotkey.error_message,
                    self.hotkey.error_code,
                )

            self.tray = TrayIcon(
                on_show_popup=lambda: self._show_popup_from_tray(),
                on_toggle_autostart=lambda: toggle_autostart(),
                on_quit=self._request_quit,
                on_lost=self._on_tray_lost,
                is_autostart_enabled=is_autostart_enabled,
                on_toggle_recording_pause=self._toggle_recording_pause,
                is_recording_paused=self.recording_state.is_paused,
            )
            self._refresh_status_ui()
            self.tray.start()
            self._refresh_status_ui()
            log.info("Clipboard History Manager started")
        except Exception:
            log.exception("Failed to initialize, cleaning up")
            self._shutdown()
            raise

    def _on_clipboard_change(self, content, content_type):
        if self.recording_state.is_paused():
            return
        if content_type == "image":
            self.db.add_entry("", content_type, image_data=content)
        elif content and content.strip():
            self.db.add_entry(content, content_type)

    def _toggle_recording_pause(self):
        paused = self.recording_state.toggle()
        if paused:
            self.monitor.cancel_pending_read()
        log.info("Recording paused" if paused else "Recording resumed")
        self._schedule_status_refresh()
        return paused

    def _on_component_status(self, key, title=None, detail=None, error_code=None):
        if title:
            self.status_store.set_issue(key, title, detail, error_code)
        else:
            self.status_store.clear_issue(key)
        self._schedule_status_refresh()

    def _set_runtime_issue(self, key, title, detail=None, error_code=None):
        self.status_store.set_issue(key, title, detail, error_code)
        self._schedule_status_refresh()

    def _clear_runtime_issue(self, key):
        self.status_store.clear_issue(key)
        self._schedule_status_refresh()

    def _schedule_status_refresh(self):
        # Worker-thread Tk calls block until mainloop starts. Startup stores the
        # status and renders it on the main thread once the tray is ready.
        self._schedule_ui_callback(self._refresh_status_ui)

    def _schedule_ui_callback(self, callback, *args):
        if not self._ui_running:
            return

        def dispatch():
            if self._ui_running:
                callback(*args)

        try:
            self.root.after(0, dispatch)
        except (RuntimeError, tk.TclError):
            log.debug("UI callback could not be scheduled", exc_info=True)

    def _refresh_status_ui(self):
        snapshot = self.status_store.snapshot()
        recording_paused = self.recording_state.is_paused()
        if self.popup:
            try:
                self.popup.set_status_snapshot(snapshot, recording_paused=recording_paused)
            except Exception:
                log.debug("Failed to refresh popup status", exc_info=True)
        if self.tray:
            try:
                self.tray.set_status_snapshot(snapshot, recording_paused=recording_paused)
            except Exception:
                log.debug("Failed to refresh tray status", exc_info=True)

    def _show_popup_from_tray(self):
        if not self._ui_running:
            return
        hotkey = getattr(self, "hotkey", None)
        if hotkey is not None and not hotkey.registered:
            # Transient RegisterHotKey conflict (e.g. back-to-back restart
            # while the old thread still holds it): one retry per tray open.
            try:
                hotkey.stop()
            except Exception:
                log.exception("Hotkey stop before retry failed")
            retry = HotkeyManager(on_activate=self._on_hotkey, on_lost=self._on_hotkey_lost)
            # Shutdown must also be able to stop a registration still in flight.
            self.hotkey = retry
            if not self._ui_running:
                return
            try:
                retry.start()
                ready = retry.wait_ready()
            except Exception:
                log.exception("Hotkey retry failed")
                ready = False
            if ready and self._ui_running:
                self._clear_runtime_issue("hotkey")
                if not retry.registered:
                    self._on_hotkey_lost(retry)
            else:
                retry.stop()
                if not self._ui_running:
                    return
                self._set_runtime_issue(
                    "hotkey", "Hotkey unavailable", retry.error_message, retry.error_code,
                )
        # Capture foreground window on the tray thread before Tk shifts focus
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        self._schedule_ui_callback(self.show_popup, hwnd)

    def _on_hotkey_lost(self, worker):
        if worker is self.hotkey:
            self._set_runtime_issue(
                "hotkey", "Hotkey unavailable", worker.error_message or "Hotkey listener stopped", worker.error_code,
            )

    def _on_hotkey(self):
        if not self._ui_running:
            return
        # Capture the foreground window NOW on the hotkey thread,
        # before Tk mainloop gets a chance to shift focus
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        self._schedule_ui_callback(self.show_popup, hwnd)

    def _request_quit(self):
        self._schedule_ui_callback(self.quit)

    def _on_tray_lost(self, icon):
        if icon is self.tray.icon:
            self._lost_icon = icon
            self._schedule_ui_callback(self._recover_tray, icon)

    def _check_tray(self, icon):
        if self._ui_running and self.tray.icon is icon and not icon.visible:
            self._recover_tray(icon)

    def _recover_tray(self, icon):
        if not self._ui_running or self.tray.icon is not icon:
            return
        if not self._tray_retried:
            self._tray_retried = True
            self._lost_icon = None
            log.warning("Tray unavailable, restarting once")
            try:
                self.tray.stop()
                self.tray.start()
                self.root.after(10000, self._check_tray, self.tray.icon)
                return
            except Exception:
                log.exception("Tray restart failed")
        log.error("Stopping because tray controls are unavailable")
        self.quit()

    def show_popup(self, prev_hwnd=None):
        if self.popup is None:
            # Defer the themed UI import and widgets until history is requested.
            import customtkinter

            from app.popup_window import PopupWindow

            customtkinter.set_appearance_mode("Dark")
            customtkinter.set_default_color_theme("blue")
            self.popup = PopupWindow(
                self.root, self.db, self.paste_engine, self.monitor,
                on_notice=self._notify_paste_status,
            )
            log.debug("History popup created (single instance)")
            self._refresh_status_ui()
        if self.popup.is_visible:
            self.popup.focus()
            return
        self.popup.show(prev_hwnd)

    def _notify_paste_status(self, message):
        if self.tray:
            self.tray.notify(message)

    def _stop_components(self):
        """Stop all started components safely (used by quit and init-failure cleanup)."""
        try:
            self.paste_engine.stop()
        except Exception:
            log.exception("Failed to stop paste engine during shutdown")
        if self.monitor:
            try:
                self.monitor.stop()
            except Exception:
                log.exception("Failed to stop monitor during shutdown")
        if self.hotkey:
            try:
                self.hotkey.stop()
            except Exception:
                log.exception("Failed to stop hotkey during shutdown")
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                log.exception("Failed to stop tray during shutdown")
        if self.db:
            try:
                self.db.close()
            except Exception:
                log.exception("Failed to stop db during shutdown")

    def _shutdown(self):
        if self._stopped:
            return
        self._stopped = True
        log.info("Shutting down...")
        self._ui_running = False
        self._stop_components()
        global _single_instance_handle
        release_single_instance(_single_instance_handle)
        _single_instance_handle = None

    def quit(self):
        self._shutdown()
        self.root.quit()

    def run(self):
        try:
            self.root.after(0, self._start_ui_dispatch)
            self.root.mainloop()
        finally:
            self._ui_running = False
            self._shutdown()

    def _start_ui_dispatch(self):
        self._ui_running = True
        if self._lost_icon is not None:
            self._recover_tray(self._lost_icon)
        else:
            self.root.after(10000, self._check_tray, self.tray.icon)
        self._refresh_status_ui()


if __name__ == "__main__":
    app = ClipboardHistoryApp()
    app.run()
