import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import app.tray_icon as tray_icon_module
from app.runtime_status import RuntimeIssue
from app.tray_icon import TRAY_BASE_TITLE, TrayIcon


class FakeIcon:
    def __init__(self):
        self.title = None
        self.update_count = 0

    def update_menu(self):
        self.update_count += 1


class TrayIconStatusTests(unittest.TestCase):
    def make_tray(self):
        return TrayIcon(
            on_show_popup=lambda: None,
            on_toggle_autostart=lambda: True,
            on_quit=lambda: None,
            is_autostart_enabled=lambda: False,
        )

    def test_status_title_and_menu_text_for_ok_and_issues(self):
        tray = self.make_tray()
        self.assertEqual(TRAY_BASE_TITLE, tray._build_title())
        self.assertFalse(tray._has_status_message())
        self.assertEqual("", tray._status_menu_text())

        tray.set_status_snapshot((RuntimeIssue("hotkey", "Hotkey unavailable", error_code=1409),))
        self.assertEqual(f"{TRAY_BASE_TITLE} - Hotkey unavailable", tray._build_title())
        self.assertTrue(tray._has_status_message())
        self.assertEqual("Status: Hotkey unavailable (1409)", tray._status_menu_text())

        tray.set_status_snapshot((
            RuntimeIssue("hotkey", "Hotkey unavailable"),
            RuntimeIssue("clipboard_listener", "Clipboard listener unavailable"),
        ))
        self.assertEqual(f"{TRAY_BASE_TITLE} - 2 issues", tray._build_title())

    def test_set_status_snapshot_updates_running_icon(self):
        tray = self.make_tray()
        tray.icon = FakeIcon()

        tray.set_status_snapshot((RuntimeIssue("clipboard_read", "Clipboard busy"),))

        self.assertEqual(f"{TRAY_BASE_TITLE} - Clipboard busy", tray.icon.title)
        self.assertEqual(1, tray.icon.update_count)

    def test_recording_pause_updates_title_and_status_without_issue_prefix(self):
        tray = self.make_tray()

        tray.set_status_snapshot((), recording_paused=True)

        self.assertEqual(f"{TRAY_BASE_TITLE} - Recording paused", tray._build_title())
        self.assertTrue(tray._has_status_message())
        self.assertEqual("Recording paused", tray._status_menu_text())

    def test_toggle_recording_pause_calls_callback_and_refreshes_icon(self):
        paused = {"value": False}

        def toggle():
            paused["value"] = not paused["value"]
            return paused["value"]

        tray = TrayIcon(
            on_show_popup=lambda: None,
            on_toggle_autostart=lambda: True,
            on_quit=lambda: None,
            is_autostart_enabled=lambda: False,
            on_toggle_recording_pause=toggle,
            is_recording_paused=lambda: paused["value"],
        )
        tray.icon = FakeIcon()

        tray._toggle_recording_pause()

        self.assertTrue(paused["value"])
        self.assertEqual(f"{TRAY_BASE_TITLE} - Recording paused", tray.icon.title)
        self.assertEqual(1, tray.icon.update_count)

    def test_double_start_creates_single_icon_and_stop_resets(self):
        tray = self.make_tray()
        with tempfile.TemporaryDirectory() as temp_dir:
            icon_path = os.path.join(temp_dir, "icon.png")
            Image.new("RGB", (16, 16)).save(icon_path)
            with mock.patch.object(tray_icon_module, "ICON_PATH", icon_path), \
                mock.patch.object(tray_icon_module.pystray, "Icon") as icon_cls, \
                mock.patch("threading.Thread"):
                icon_cls.side_effect = lambda *args, **kwargs: mock.MagicMock()
                tray.start()
                tray.start()
                self.assertEqual(1, icon_cls.call_count)
                self.assertIsNotNone(tray.icon)
                tray.stop()
                self.assertIsNone(tray.icon)
                tray.start()
                self.assertEqual(2, icon_cls.call_count)
                self.assertIsNotNone(tray.icon)
                tray.stop()
                self.assertIsNone(tray.icon)

    def test_invalid_icon_falls_back_in_memory_on_read_only_install(self):
        tray = self.make_tray()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "icon.png"
            path.write_bytes(b"synthetic invalid image")
            with mock.patch.object(tray_icon_module, "ICON_PATH", path), \
                    mock.patch("app.create_icon.create_icon", side_effect=PermissionError) as create, \
                    mock.patch.object(tray_icon_module.pystray, "Icon") as factory, \
                    mock.patch("threading.Thread"):
                tray.start()
                create.assert_not_called()
                self.assertEqual(b"synthetic invalid image", path.read_bytes())
                self.assertEqual((64, 64), factory.call_args.kwargs["icon"].size)
                tray.stop()

    def test_tray_worker_reports_failure_and_ignores_stopped_icon(self):
        for reason in ("exception", "unexpected return", "setup", "stopped"):
            with self.subTest(reason=reason):
                tray = self.make_tray()
                tray.on_lost = mock.Mock()
                icon = tray.icon = mock.Mock()
                if reason == "exception":
                    icon.run.side_effect = RuntimeError("synthetic run error")
                elif reason == "setup":
                    type(icon).visible = mock.PropertyMock(side_effect=RuntimeError("synthetic setup error"))
                    icon.run.side_effect = lambda setup, icon=icon: setup(icon)
                elif reason == "stopped":
                    icon.run.side_effect = lambda setup, tray=tray: tray.stop()
                tray._run(icon)
                if reason == "stopped":
                    tray.on_lost.assert_not_called()
                else:
                    tray.on_lost.assert_called_once_with(icon)

    def test_notify_backend_error_logs_warning_without_raising(self):
        tray = self.make_tray()
        tray.icon = mock.MagicMock()
        tray.icon.notify.side_effect = ValueError("synthetic backend failure")
        with self.assertLogs("app.tray_icon", level="WARNING"):
            tray.notify("synthetic notice")


if __name__ == "__main__":
    unittest.main()
