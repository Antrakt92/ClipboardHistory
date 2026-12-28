import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


class ApplicationStartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the entry point without acquiring the real application's mutex.
        with mock.patch("app.single_instance.acquire_single_instance", return_value=SimpleNamespace(
            acquired=True, already_running=False, handle=123
        )):
            namespace = runpy.run_path(str(Path(__file__).resolve().parents[1] / "main.pyw"))
        cls.app_class = namespace["ClipboardHistoryApp"]
        cls.namespace = cls.app_class.__init__.__globals__

    def test_hotkey_and_tray_requests_before_mainloop_do_not_call_tk(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = False

        app._on_hotkey()
        app._show_popup_from_tray()

        app.root.after.assert_not_called()

    def test_queued_hotkey_is_ignored_after_shutdown_begins(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = True
        app.show_popup = mock.Mock()

        with mock.patch.object(self.namespace["ctypes"].windll.user32, "GetForegroundWindow", return_value=123):
            app._on_hotkey()
        callback = app.root.after.call_args.args[1]
        app._ui_running = False
        callback()

        app.show_popup.assert_not_called()

    def test_tk_shutdown_error_does_not_escape_hotkey_or_tray_callback(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app.root.after.side_effect = RuntimeError("synthetic mainloop shutdown")
        app._ui_running = True

        with mock.patch.object(self.namespace["ctypes"].windll.user32, "GetForegroundWindow", return_value=123):
            app._on_hotkey()
            app._show_popup_from_tray()

    def test_active_hotkey_preserves_original_foreground_target(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = True
        app.show_popup = mock.Mock()

        with mock.patch.object(self.namespace["ctypes"].windll.user32, "GetForegroundWindow", return_value=123):
            app._on_hotkey()
        app.root.after.call_args.args[1]()

        app.show_popup.assert_called_once_with(123)

    def test_tray_quit_is_gated_by_mainloop_lifetime(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app.quit = mock.Mock()
        app._ui_running = False

        app._request_quit()
        app.root.after.assert_not_called()
        app._ui_running = True
        app._request_quit()
        app.root.after.call_args.args[1]()

        app.quit.assert_called_once_with()

    def test_worker_dispatch_starts_only_once_mainloop_processes_events(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = False
        app._refresh_status_ui = mock.Mock()
        states = []

        def mainloop():
            states.append(app._ui_running)
            app.root.after.call_args.args[1]()
            states.append(app._ui_running)

        app.root.mainloop.side_effect = mainloop
        app.tray = mock.Mock()
        app._lost_icon = None
        app._shutdown = mock.Mock()
        app.run()

        self.assertEqual([False, True], states)
        self.assertFalse(app._ui_running)
        app._refresh_status_ui.assert_called_once_with()

    def test_mainloop_exit_always_stops_services_and_releases_mutex_once(self):
        for mode in ("return", "raise", "quit", "paste failure"):
            with self.subTest(mode=mode):
                app = self.app_class.__new__(self.app_class)
                app._stopped = False
                app.root = mock.Mock()
                app.paste_engine, app.monitor, app.hotkey, app.tray, app.db = (mock.Mock() for _ in range(5))
                if mode == "quit":
                    app.root.mainloop.side_effect = app.quit
                elif mode == "raise":
                    app.root.mainloop.side_effect = RuntimeError("synthetic loop error")
                elif mode == "paste failure":
                    app.paste_engine.stop.side_effect = RuntimeError("synthetic paste error")
                release = mock.Mock()
                with mock.patch.dict(self.namespace, {"release_single_instance": release}):
                    if mode == "raise":
                        with self.assertRaisesRegex(RuntimeError, "synthetic loop error"):
                            app.run()
                    else:
                        app.run()
                for worker in (app.paste_engine, app.monitor, app.hotkey, app.tray):
                    worker.stop.assert_called_once_with()
                app.db.close.assert_called_once_with()
                release.assert_called_once_with(123)
                self.assertFalse(app._ui_running)

    def test_tray_failure_before_dispatch_retries_once_then_quits(self):
        app = self.app_class.__new__(self.app_class)
        app._ui_running = False
        app._tray_retried = False
        app.root, app.tray, app.quit, app._refresh_status_ui = (mock.Mock() for _ in range(4))
        old, new = object(), object()
        app.tray.icon = old
        app.tray.start.side_effect = lambda: setattr(app.tray, "icon", new)
        app._on_tray_lost(old)
        app.root.after.assert_not_called()
        app._start_ui_dispatch()
        app.tray.stop.assert_called_once()
        app.tray.start.assert_called_once()
        app._on_tray_lost(new)
        app.root.after.call_args.args[1]()
        app.quit.assert_called_once()
        app.tray.start.assert_called_once()

    def test_tray_timeout_ignores_replaced_or_visible_icons_and_stops_on_restart_error(self):
        app = self.app_class.__new__(self.app_class)
        app._ui_running = True
        app._tray_retried = False
        app.tray, app.quit = mock.Mock(), mock.Mock()
        icon = app.tray.icon
        icon.visible = True
        app._check_tray(mock.Mock(visible=False))
        app._check_tray(icon)
        app.tray.stop.assert_not_called()
        icon.visible = False
        app.tray.start.side_effect = RuntimeError("synthetic backend error")
        app._check_tray(icon)
        app.tray.stop.assert_called_once()
        app.tray.start.assert_called_once()
        app.quit.assert_called_once()

    def test_status_callback_before_mainloop_does_not_call_tk(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = False

        app._schedule_status_refresh()

        app.root.after.assert_not_called()

    def test_first_show_creates_popup_once_and_reuses_it(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app.db = mock.Mock()
        app.paste_engine = mock.Mock()
        app.monitor = mock.Mock()
        app.popup = None
        app._refresh_status_ui = mock.Mock()

        with mock.patch("app.popup_window.PopupWindow") as popup_factory:
            popup_factory.return_value.is_visible = False
            app.show_popup(123)
            app.show_popup(456)

        popup_factory.assert_called_once_with(
            app.root, app.db, app.paste_engine, app.monitor,
            on_notice=app._notify_paste_status,
        )
        self.assertEqual([mock.call(123), mock.call(456)], app.popup.show.call_args_list)
        app._refresh_status_ui.assert_called_once_with()

    def test_pause_invalidates_pending_reads_and_shutdown_cancels_paste_first(self):
        app = self.app_class.__new__(self.app_class)
        app.recording_state = self.namespace["RecordingState"]()
        app._schedule_status_refresh = mock.Mock()
        services = mock.Mock()
        app.monitor, app.paste_engine = services.monitor, services.paste_engine
        app.hotkey = app.tray = app.db = None
        self.assertTrue(app._toggle_recording_pause())
        self.assertFalse(app._toggle_recording_pause())
        app._stop_components()
        self.assertEqual([
            mock.call.monitor.cancel_pending_read(), mock.call.paste_engine.stop(), mock.call.monitor.stop(),
        ], services.mock_calls)

    def test_startup_does_not_construct_popup(self):
        root = mock.Mock()
        replacements = {name: mock.Mock() for name in (
            "ensure_data_dir", "configure_logging", "migrate_legacy_db",
            "Database", "ClipboardMonitor", "HotkeyManager", "TrayIcon",
        )}
        replacements["load_privacy_settings"] = mock.Mock(return_value={
            "retention_days": 7, "excluded_processes": ("synthetic.exe",),
        })
        with mock.patch.dict(self.namespace, replacements), \
            mock.patch("tkinter.Tk", return_value=root), \
            mock.patch("customtkinter.CTk", return_value=root), \
            mock.patch("app.popup_window.PopupWindow") as popup_factory, \
            mock.patch.dict(self.namespace, {"PopupWindow": popup_factory}):
            app = self.app_class()

        self.assertIsNone(app.popup)
        popup_factory.assert_not_called()
        root.after.assert_not_called()
        replacements["Database"].assert_called_once_with(
            self.namespace["DB_PATH"], retention_days=7,
        )
        self.assertEqual(
            ("synthetic.exe",),
            replacements["ClipboardMonitor"].call_args.kwargs["excluded_processes"],
        )

    def test_startup_timeout_stops_worker_until_a_tray_retry(self):
        services = {name: mock.Mock() for name in (
            "ensure_data_dir", "configure_logging", "migrate_legacy_db",
            "Database", "ClipboardMonitor", "HotkeyManager", "TrayIcon",
        )}
        services["load_privacy_settings"] = mock.Mock(return_value={
            "retention_days": 7, "excluded_processes": (),
        })
        worker = services["HotkeyManager"].return_value
        worker.wait_ready.return_value = False
        worker.error_message = worker.error_code = None
        with mock.patch.dict(self.namespace, services), mock.patch("tkinter.Tk"):
            app = self.app_class()
        worker.stop.assert_called_once()
        self.assertIn("hotkey", [issue.key for issue in app.status_store.snapshot()])

    def test_notices_only_report_loss_of_current_hotkey_worker(self):
        app = self.app_class.__new__(self.app_class)
        app._set_runtime_issue = mock.Mock()
        app.hotkey = mock.Mock(error_message=None, error_code=None)
        app._on_hotkey_lost(mock.Mock())
        app._set_runtime_issue.assert_not_called()
        app._on_hotkey_lost(app.hotkey)
        app._set_runtime_issue.assert_called_once_with("hotkey", "Hotkey unavailable", "Hotkey listener stopped", None)

    def test_tray_open_retries_failed_hotkey_registration(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = True
        app.show_popup = mock.Mock()
        app._clear_runtime_issue = mock.Mock()
        old = mock.Mock()
        old.registered = False
        old.error_message = "Ctrl+Shift+V hotkey could not be registered"
        app.hotkey = old
        fresh = mock.Mock()
        fresh.wait_ready.return_value = True
        with mock.patch.dict(self.namespace, {"HotkeyManager": mock.Mock(return_value=fresh)}), \
            mock.patch.object(self.namespace["ctypes"].windll.user32, "GetForegroundWindow", return_value=123):
            app._show_popup_from_tray()

        fresh.start.assert_called_once()
        self.assertIs(app.hotkey, fresh)
        app._clear_runtime_issue.assert_called_once_with("hotkey")

    def test_tray_hotkey_retry_releases_unavailable_and_late_workers(self):
        for reason in ("timeout", "shutdown"):
            with self.subTest(reason=reason):
                app = self.app_class.__new__(self.app_class)
                app.root = mock.Mock()
                app._ui_running = True
                app.show_popup = mock.Mock()
                app._clear_runtime_issue = mock.Mock()
                app._set_runtime_issue = mock.Mock()
                old = mock.Mock(registered=False, error_message=None)
                app.hotkey = old
                fresh = mock.Mock()

                def finish_registration(reason=reason, app=app):
                    if reason == "shutdown":
                        app._ui_running = False
                        return True
                    return False

                fresh.wait_ready.side_effect = finish_registration
                factory = mock.Mock(return_value=fresh)
                with mock.patch.dict(self.namespace, {"HotkeyManager": factory}), \
                        mock.patch.object(self.namespace["ctypes"].windll.user32,
                                          "GetForegroundWindow", return_value=123):
                    app._show_popup_from_tray()
                old.stop.assert_called_once()
                fresh.stop.assert_called_once()
                app._clear_runtime_issue.assert_not_called()
                if reason == "timeout":
                    app._set_runtime_issue.assert_called_once_with(
                        "hotkey", "Hotkey unavailable", fresh.error_message, fresh.error_code,
                    )
                    app.root.after.assert_called_once()
                else:
                    app.root.after.assert_not_called()

    def test_rapid_repeated_show_creates_single_popup(self):
        created = []

        class SinglePopup:
            def __init__(self, *args, **kwargs):
                created.append(1)
                self._visible = False
                self.shows = 0

            @property
            def is_visible(self):
                return self._visible

            def show(self, prev_hwnd=None):
                self._visible = True
                self.shows += 1

            def focus(self):
                self.shows += 1

            def set_status_snapshot(self, snapshot, recording_paused=False):
                pass

        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = True
        app.popup = None
        app.db = mock.Mock()
        app.paste_engine = mock.Mock()
        app.monitor = mock.Mock()
        app.status_store = mock.Mock()
        app.status_store.snapshot.return_value = ()
        app.recording_state = mock.Mock()
        app.recording_state.is_paused.return_value = False
        app.tray = None
        with mock.patch("app.popup_window.PopupWindow", SinglePopup):
            for _ in range(50):
                app.show_popup(123)
            for _ in range(50):
                app.show_popup(None)

        self.assertEqual(1, len(created))
        self.assertEqual(100, app.popup.shows)

    def test_tray_open_keeps_working_hotkey(self):
        app = self.app_class.__new__(self.app_class)
        app.root = mock.Mock()
        app._ui_running = True
        app.show_popup = mock.Mock()
        app._clear_runtime_issue = mock.Mock()
        healthy = mock.Mock()
        healthy.registered = True
        healthy.error_message = None
        app.hotkey = healthy
        factory = mock.Mock()
        with mock.patch.dict(self.namespace, {"HotkeyManager": factory}), \
            mock.patch.object(self.namespace["ctypes"].windll.user32, "GetForegroundWindow", return_value=123):
            app._show_popup_from_tray()

        factory.assert_not_called()
        self.assertIs(app.hotkey, healthy)
        app._clear_runtime_issue.assert_not_called()

    def test_invalid_privacy_settings_stop_before_monitor_starts(self):
        root = mock.Mock()
        monitor = mock.Mock()
        with mock.patch.dict(self.namespace, {
                "ensure_data_dir": mock.Mock(),
                "configure_logging": mock.Mock(),
                "migrate_legacy_db": mock.Mock(),
                "load_privacy_settings": mock.Mock(side_effect=ValueError("invalid privacy settings")),
                "ClipboardMonitor": monitor,
            }), \
            mock.patch("tkinter.Tk", return_value=root), \
            self.assertRaisesRegex(ValueError, "invalid privacy settings"):
            self.app_class()
        monitor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
