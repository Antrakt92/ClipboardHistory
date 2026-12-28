import ctypes
import io
import struct
import threading
import unittest
from unittest import mock

import pywintypes
import winerror
from PIL import Image

from app import clipboard_monitor
from app.clipboard_monitor import (
    CLIPBOARD_READ_BUSY,
    CLIPBOARD_READ_ERROR,
    CLIPBOARD_READ_OK,
    CLIPBOARD_READ_SKIPPED,
    ClipboardMonitor,
)
from app.config import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_RAW_IMAGE_BYTES
from app.database import Database

OLD_RAW_IMAGE_BYTES = 5 * 1024 * 1024


def setUpModule():
    sequence = mock.patch.object(clipboard_monitor.user32, "GetClipboardSequenceNumber", return_value=101)
    sequence.start()
    unittest.addModuleCleanup(sequence.stop)


def make_dib(width, height, color=(32, 96, 160)):
    image = Image.new("RGB", (width, height), color)
    try:
        with io.BytesIO() as buffer:
            image.save(buffer, format="BMP")
            return buffer.getvalue()[14:]
    finally:
        image.close()


def make_dib_header(width, height):
    header = bytearray(40)
    struct.pack_into("<IiiHHIIiiII", header, 0, 40, width, height, 1, 24, 0, 0, 0, 0, 0, 0)
    return bytes(header)


def make_indexed_dib(header_size, bits, compression):
    # Two red pixels, with either a padded raw row or a short RLE run and EOB.
    pixels = (b'\x02\x01\x00\x01' if bits == 8 else b'\x02\x11\x00\x01')
    if compression == 0:
        pixels = (b'\x01\x01\x00\x00' if bits == 8 else b'\x11\x00\x00\x00')
    header = bytearray(header_size)
    struct.pack_into('<IiiHHIIiiII', header, 0, header_size, 2, 1, 1, bits,
                     compression, len(pixels), 0, 0, 1 << bits, 0)
    palette = bytearray((1 << bits) * 4)
    palette[4:8] = b'\x00\x00\xff\x00'
    return bytes(header) + bytes(palette) + pixels


class ClipboardMonitorImageTests(unittest.TestCase):
    def test_delayed_open_cancelled_by_pause_never_fetches_the_payload(self):
        monitor = ClipboardMonitor(mock.Mock())
        with mock.patch.object(clipboard_monitor, "win32clipboard") as cb:
            cb.OpenClipboard.side_effect = monitor.cancel_pending_read
            cb.CF_UNICODETEXT = 13
            cb.IsClipboardFormatAvailable.side_effect = lambda fmt: fmt == 13
            cb.GetClipboardData.return_value = "synthetic"
            self.assertEqual(CLIPBOARD_READ_SKIPPED, monitor._read_clipboard_once())
            cb.CloseClipboard.assert_called_once()
            cb.GetClipboardData.assert_not_called()
        monitor.on_new_content.assert_not_called()

    def test_file_drop_is_tagged_as_text_paths_for_clear_popup_label(self):
        callback = mock.Mock()
        monitor = ClipboardMonitor(callback)
        with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=lambda fmt: fmt == 15), \
            mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", return_value=(r"C:\synthetic\one.txt", r"C:\synthetic\two.txt")):
            self.assertEqual(CLIPBOARD_READ_OK, monitor._read_clipboard_once())
        callback.assert_called_once_with("C:\\synthetic\\one.txt\nC:\\synthetic\\two.txt", "file_paths")

    def test_owner_process_name_uses_exact_executable_basename(self):
        def process_id(_owner, output):
            ctypes.cast(output, ctypes.POINTER(ctypes.wintypes.DWORD)).contents.value = 123
            return 1

        def process_path(_handle, _flags, output, _length):
            output.value = r"C:\Private Folder\PRIVATEAPP.EXE"
            return 1

        with mock.patch.object(clipboard_monitor.user32, "GetClipboardOwner", return_value=99), \
            mock.patch.object(clipboard_monitor.user32, "GetWindowThreadProcessId", side_effect=process_id), \
            mock.patch.object(clipboard_monitor.kernel32, "OpenProcess", return_value=456), \
            mock.patch.object(clipboard_monitor.kernel32, "QueryFullProcessImageNameW", side_effect=process_path), \
            mock.patch.object(clipboard_monitor.kernel32, "CloseHandle") as close_handle:
            self.assertEqual("privateapp.exe", clipboard_monitor._clipboard_owner_process_name())
        close_handle.assert_called_once_with(456)

    def test_process_exclusion_skips_content_before_read_and_unknown_owner_fails_closed(self):
        for owner_name in ("privateapp.exe", None):
            with self.subTest(owner_name=owner_name):
                callback = mock.Mock()
                monitor = ClipboardMonitor(callback, excluded_processes=("privateapp.exe",))
                with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard") as close, \
                    mock.patch.object(clipboard_monitor, "_clipboard_owner_process_name", return_value=owner_name), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", return_value=True), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData") as get_data:
                    self.assertEqual(CLIPBOARD_READ_OK, monitor._read_clipboard_once())
                callback.assert_not_called()
                get_data.assert_not_called()
                close.assert_called_once_with()

    def test_known_allowed_process_is_captured_with_exclusion_policy(self):
        callback = mock.Mock()
        monitor = ClipboardMonitor(callback, excluded_processes=("privateapp.exe",))
        with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"), \
            mock.patch.object(clipboard_monitor, "_clipboard_owner_process_name", return_value="editor.exe"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=lambda fmt: fmt == clipboard_monitor.win32clipboard.CF_UNICODETEXT), \
            mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", return_value="synthetic allowed content"):
            self.assertEqual(CLIPBOARD_READ_OK, monitor._read_clipboard_once())
        callback.assert_called_once_with("synthetic allowed content", "text")

    def test_clipboard_history_privacy_markers_skip_content(self):
        for name, payload in (
            ("ExcludeClipboardContentFromMonitorProcessing", b""),
            ("CanIncludeInClipboardHistory", struct.pack("<I", 0)),
            ("CanIncludeInClipboardHistory", b"malformed"[:2]),
        ):
            with self.subTest(format=name, payload=payload):
                marker = clipboard_monitor.win32clipboard.RegisterClipboardFormat(name)
                text_format = clipboard_monitor.win32clipboard.CF_UNICODETEXT
                callback = mock.Mock()
                monitor = ClipboardMonitor(callback)
                with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard") as close, \
                    mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=lambda fmt, formats=(marker, text_format): fmt in formats), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", side_effect=lambda fmt, payload=payload, marker=marker: payload if fmt == marker else "synthetic opt-out text") as get_data:
                    monitor._read_clipboard_once()
                callback.assert_not_called()
                self.assertNotIn(mock.call(text_format), get_data.call_args_list)
                close.assert_called_once_with()

    def test_explicit_history_opt_in_and_cloud_only_opt_out_allow_local_history(self):
        for name, payload in (
            ("CanIncludeInClipboardHistory", struct.pack("<I", 1)),
            ("CanUploadToCloudClipboard", struct.pack("<I", 0)),
        ):
            with self.subTest(format=name):
                marker = clipboard_monitor.win32clipboard.RegisterClipboardFormat(name)
                text_format = clipboard_monitor.win32clipboard.CF_UNICODETEXT
                callback = mock.Mock()
                monitor = ClipboardMonitor(callback)
                with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=lambda fmt, formats=(marker, text_format): fmt in formats), \
                    mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", side_effect=lambda fmt, payload=payload, marker=marker: payload if fmt == marker else "synthetic history text"):
                    monitor._read_clipboard_once()
                callback.assert_called_once_with("synthetic history text", "text")

    def test_paused_monitor_does_not_open_or_process_clipboard(self):
        callback = mock.Mock()
        monitor = ClipboardMonitor(callback, should_record=lambda: False)
        with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard") as open_clipboard, \
            mock.patch.object(monitor, "_process_dib_image") as process_image:
            self.assertEqual(CLIPBOARD_READ_SKIPPED, monitor._read_clipboard_once())
        open_clipboard.assert_not_called()
        process_image.assert_not_called()
        callback.assert_not_called()

    def test_pause_during_read_skips_image_conversion_and_storage(self):
        callback = mock.Mock()
        monitor = ClipboardMonitor(callback, should_record=mock.Mock(side_effect=[True, True, False]))
        with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=[False, False, False, False, True]), \
            mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", return_value=make_dib(32, 24)), \
            mock.patch.object(monitor, "_process_dib_image") as process_image:
            self.assertEqual(CLIPBOARD_READ_OK, monitor._read_clipboard_once())
        process_image.assert_not_called()
        callback.assert_not_called()

    def test_pause_and_resume_before_read_completes_discards_pending_copy(self):
        store = mock.Mock()
        monitor = ClipboardMonitor(store)
        with mock.patch.object(clipboard_monitor, "win32clipboard") as cb:
            cb.CF_UNICODETEXT = 13
            cb.IsClipboardFormatAvailable.side_effect = lambda fmt: fmt == 13
            cb.GetClipboardData.return_value = "fixture"
            cb.CloseClipboard.side_effect = monitor.cancel_pending_read
            self.assertEqual(CLIPBOARD_READ_SKIPPED, monitor._read_clipboard_once())
        store.assert_not_called()

    def test_paused_skip_preserves_active_read_issue(self):
        statuses = []
        monitor = ClipboardMonitor(
            lambda *_args: None,
            on_status=lambda *args: statuses.append(args),
            should_record=lambda: False,
        )
        monitor._clipboard_read_issue = CLIPBOARD_READ_ERROR

        monitor._read_clipboard()

        self.assertTrue(monitor._clipboard_read_issue)
        self.assertEqual([], statuses)

    def test_stored_png_cap_is_12_mib(self):
        self.assertEqual(12 * 1024 * 1024, MAX_IMAGE_BYTES)

    def test_small_dib_passes_gates_and_converts_to_png(self):
        dib = make_dib(32, 24)

        png_bytes = ClipboardMonitor._process_dib_image(dib)

        self.assertIsNotNone(png_bytes)
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_small_bitfields_dib_converts_to_png(self):
        header = struct.pack('<IiiHHIIiiII', 40, 1, 1, 1, 16, 3, 4, 0, 0, 0, 0)
        masks = struct.pack('<III', 0xF800, 0x07E0, 0x001F)
        dib = header + masks + b'\x00\xf8\x00\x00'

        png_bytes = ClipboardMonitor._process_dib_image(dib)

        self.assertIsNotNone(png_bytes)
        with Image.open(io.BytesIO(png_bytes)) as image:
            self.assertEqual((255, 0, 0), image.convert('RGB').getpixel((0, 0)))

    def test_uncompressed_indexed_dib_converts_to_png(self):
        for header_size in (40, 108, 124):
            for bits in (4, 8):
                with self.subTest(header_size=header_size, bits=bits):
                    dib = make_indexed_dib(header_size, bits, 0)
                    png_bytes = ClipboardMonitor._process_dib_image(dib)
                    self.assertIsNotNone(png_bytes)
                    with Image.open(io.BytesIO(png_bytes)) as image:
                        rgb = image.convert('RGB')
                        self.assertEqual((255, 0, 0), rgb.getpixel((0, 0)))
                        self.assertEqual((255, 0, 0), rgb.getpixel((1, 0)))

    def test_full_hd_and_1440p_raw_dibs_clear_new_raw_gate(self):
        for width, height in ((1920, 1080), (2560, 1440)):
            with self.subTest(size=(width, height)):
                dib = make_dib(width, height)

                self.assertGreater(len(dib), OLD_RAW_IMAGE_BYTES)
                self.assertLessEqual(len(dib), MAX_RAW_IMAGE_BYTES)
                self.assertTrue(ClipboardMonitor._is_raw_dib_size_allowed(dib))
                self.assertTrue(ClipboardMonitor._is_dib_pixel_count_allowed(dib))

    def test_raw_dib_over_raw_cap_is_rejected_before_conversion(self):
        class OversizedDib:
            def __bool__(self):
                return True

            def __len__(self):
                return MAX_RAW_IMAGE_BYTES + 1

        with mock.patch.object(ClipboardMonitor, "_dib_to_png") as dib_to_png:
            self.assertIsNone(ClipboardMonitor._process_dib_image(OversizedDib()))

        dib_to_png.assert_not_called()

    def test_dib_over_pixel_cap_is_rejected_before_conversion(self):
        header = make_dib_header(MAX_IMAGE_PIXELS + 1, 1)

        with mock.patch.object(ClipboardMonitor, "_dib_to_png") as dib_to_png:
            self.assertIsNone(ClipboardMonitor._process_dib_image(header))

        dib_to_png.assert_not_called()

    def test_short_dib_is_rejected(self):
        self.assertIsNone(ClipboardMonitor._process_dib_image(bytes(10)))
        self.assertIsNone(ClipboardMonitor._dib_to_png(bytes(10)))

    def test_rle_dib_is_rejected_before_pillow_decoding(self):
        for header_size in (40, 108, 124):
            for bits, compression in ((8, 1), (4, 2)):
                with self.subTest(header_size=header_size, compression=compression):
                    dib = make_indexed_dib(header_size, bits, compression)
                    with mock.patch.object(clipboard_monitor.Image, "open") as open_image:
                        self.assertIsNone(ClipboardMonitor._process_dib_image(dib))
                        self.assertIsNone(ClipboardMonitor._dib_to_png(dib))
                    open_image.assert_not_called()

    def test_rle_clipboard_image_is_not_recorded(self):
        dib = make_indexed_dib(40, 8, 1)
        callback = mock.Mock()
        monitor = ClipboardMonitor(callback)
        with mock.patch.object(monitor, '_allows_history_capture', return_value=True), \
            mock.patch.object(clipboard_monitor.win32clipboard, 'OpenClipboard'), \
            mock.patch.object(clipboard_monitor.win32clipboard, 'CloseClipboard'), \
            mock.patch.object(clipboard_monitor.win32clipboard, 'IsClipboardFormatAvailable', side_effect=lambda fmt: fmt == 8), \
            mock.patch.object(clipboard_monitor.win32clipboard, 'GetClipboardData', return_value=dib), \
            mock.patch.object(ClipboardMonitor, '_dib_to_png', wraps=ClipboardMonitor._dib_to_png) as convert, \
            mock.patch.object(clipboard_monitor.Image, 'open') as open_image:
            self.assertEqual(CLIPBOARD_READ_OK, monitor._read_clipboard_once())
        convert.assert_called_once_with(dib)
        open_image.assert_not_called()
        callback.assert_not_called()

    def test_bad_header_size_dib_is_rejected(self):
        header = bytearray(make_dib_header(32, 24))
        struct.pack_into("<I", header, 0, 32)

        self.assertIsNone(ClipboardMonitor._process_dib_image(bytes(header)))

    def test_truncated_bitfields_dib_is_rejected(self):
        header = bytearray(make_dib_header(32, 24))
        struct.pack_into("<I", header, 16, 3)  # BI_BITFIELDS, no masks/pixels

        self.assertIsNone(ClipboardMonitor._process_dib_image(bytes(header)))

    def test_dib_to_png_validates_header_through_shared_helper(self):
        dib = make_dib(32, 24)

        with mock.patch.object(
            ClipboardMonitor, "_dib_dimensions", return_value=None
        ) as dimensions:
            self.assertIsNone(ClipboardMonitor._dib_to_png(dib))

        dimensions.assert_called_once_with(dib)

    def test_png_over_stored_cap_is_rejected_after_conversion(self):
        dib = make_dib(32, 24)
        png_bytes = ClipboardMonitor._dib_to_png(dib)
        self.assertIsNotNone(png_bytes)

        with mock.patch.object(clipboard_monitor, "MAX_IMAGE_BYTES", len(png_bytes) - 1):
            self.assertIsNone(ClipboardMonitor._process_dib_image(dib))

    def test_normal_solid_screenshot_is_accepted(self):
        dib = make_dib(1920, 1080)

        png_bytes = ClipboardMonitor._process_dib_image(dib)

        self.assertIsNotNone(png_bytes)
        self.assertLessEqual(len(png_bytes), MAX_IMAGE_BYTES)


class FakeUser32:
    def __init__(self, register_class=True, create_window=100, add_listener=True):
        self.register_class = register_class
        self.create_window = create_window
        self.add_listener = add_listener
        self.destroy_calls = []
        self.unregister_calls = []
        self.remove_listener_calls = []

    def RegisterClassW(self, wc):
        return self.register_class

    def CreateWindowExW(self, *args):
        return self.create_window

    def AddClipboardFormatListener(self, hwnd):
        return self.add_listener

    def RemoveClipboardFormatListener(self, hwnd):
        self.remove_listener_calls.append(hwnd)
        return True

    def DestroyWindow(self, hwnd):
        self.destroy_calls.append(hwnd)
        return True

    def UnregisterClassW(self, class_name, hinstance):
        self.unregister_calls.append((class_name, hinstance))
        return True

    def GetMessageW(self, msg, hwnd, min_filter, max_filter):
        return 0

    def TranslateMessage(self, msg):
        return True

    def DispatchMessageW(self, msg):
        return True

    def PostThreadMessageW(self, thread_id, msg, wparam, lparam):
        return True


class FakeKernel32:
    def __init__(self, error=5):
        self.error = error

    def GetCurrentThreadId(self):
        return 321

    def GetModuleHandleW(self, name):
        return 654

    def GetLastError(self):
        return self.error


class FakeTimer:
    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.daemon = False
        self.started = False
        self.cancelled = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


class FakeTimerFactory:
    def __init__(self):
        self.timers = []

    def __call__(self, delay, callback):
        timer = FakeTimer(delay, callback)
        self.timers.append(timer)
        return timer


class RetryMonitor(ClipboardMonitor):
    def __init__(self, results, **kwargs):
        super().__init__(on_new_content=lambda content, content_type: None, **kwargs)
        self.results = list(results)
        self.read_calls = 0

    def _read_clipboard_once(self, expected_generation=None):
        self.read_calls += 1
        return self.results.pop(0)


class ClipboardMonitorStartupTests(unittest.TestCase):
    def test_message_failure_clears_readiness_and_reports_unavailable(self):
        api = FakeUser32()
        api.GetMessageW = mock.Mock(return_value=-1)
        status = mock.Mock()
        monitor = ClipboardMonitor(mock.Mock(), on_status=status)
        with mock.patch.object(clipboard_monitor, "user32", api), \
                mock.patch.object(clipboard_monitor, "kernel32", FakeKernel32(error=6)):
            monitor._run()
        self.assertFalse(monitor.wait_ready(timeout=0))
        self.assertFalse(monitor._running.is_set())
        self.assertEqual("Clipboard listener unavailable", status.call_args.args[1])
        self.assertEqual(6, status.call_args.args[3])
        self.assertEqual([100], api.destroy_calls)

    def test_listener_registration_success_sets_ready_state_and_cleans_up(self):
        fake_user32 = FakeUser32()
        fake_kernel32 = FakeKernel32()
        statuses = []
        monitor = ClipboardMonitor(
            on_new_content=lambda content, content_type: None,
            on_status=lambda *args: statuses.append(args),
        )

        def stop_after_ready(*_args):
            self.assertTrue(monitor.listener_registered)
            self.assertTrue(monitor.wait_ready(timeout=0))
            monitor._running.clear()
            return 0

        fake_user32.GetMessageW = stop_after_ready
        with mock.patch.object(clipboard_monitor, "user32", fake_user32), \
            mock.patch.object(clipboard_monitor, "kernel32", fake_kernel32):
            monitor._run()

        self.assertFalse(monitor.listener_registered)
        self.assertFalse(monitor.wait_ready(timeout=0))
        self.assertIsNone(monitor.startup_error_code)
        self.assertEqual([("clipboard_listener", None, None, None)], statuses)
        self.assertEqual([100], fake_user32.remove_listener_calls)
        self.assertEqual([100], fake_user32.destroy_calls)
        self.assertEqual([("ClipboardHistoryMonitor", 654)], fake_user32.unregister_calls)

    def test_register_class_failure_records_error_and_skips_cleanup(self):
        fake_user32 = FakeUser32(register_class=False)
        fake_kernel32 = FakeKernel32(error=1410)
        statuses = []
        monitor = ClipboardMonitor(
            on_new_content=lambda content, content_type: None,
            on_status=lambda *args: statuses.append(args),
        )

        with mock.patch.object(clipboard_monitor, "user32", fake_user32), \
            mock.patch.object(clipboard_monitor, "kernel32", fake_kernel32), \
            self.assertLogs("app.clipboard_monitor", level="ERROR"):
            monitor._run()

        self.assertFalse(monitor.listener_registered)
        self.assertEqual(1410, monitor.startup_error_code)
        self.assertEqual("RegisterClassW failed for clipboard monitor", monitor.startup_error_message)
        self.assertEqual([], fake_user32.remove_listener_calls)
        self.assertEqual([], fake_user32.destroy_calls)
        self.assertEqual([], fake_user32.unregister_calls)
        self.assertEqual("clipboard_listener", statuses[0][0])
        self.assertEqual("Clipboard listener unavailable", statuses[0][1])

    def test_add_listener_failure_records_error_and_does_not_remove_listener(self):
        fake_user32 = FakeUser32(add_listener=False)
        fake_kernel32 = FakeKernel32(error=8)
        monitor = ClipboardMonitor(on_new_content=lambda content, content_type: None)

        with mock.patch.object(clipboard_monitor, "user32", fake_user32), \
            mock.patch.object(clipboard_monitor, "kernel32", fake_kernel32), \
            self.assertLogs("app.clipboard_monitor", level="ERROR") as logs:
            monitor._run()

        self.assertFalse(monitor.listener_registered)
        self.assertFalse(monitor.wait_ready(timeout=0))
        self.assertEqual(8, monitor.startup_error_code)
        self.assertEqual("AddClipboardFormatListener failed for clipboard monitor", monitor.startup_error_message)
        self.assertEqual([], fake_user32.remove_listener_calls)
        self.assertEqual([100], fake_user32.destroy_calls)
        self.assertEqual([("ClipboardHistoryMonitor", 654)], fake_user32.unregister_calls)
        self.assertIn("AddClipboardFormatListener failed", "\n".join(logs.output))

    def test_create_window_failure_records_error_and_unregisters_class(self):
        fake_user32 = FakeUser32(create_window=0)
        fake_kernel32 = FakeKernel32(error=1400)
        monitor = ClipboardMonitor(on_new_content=lambda content, content_type: None)

        with mock.patch.object(clipboard_monitor, "user32", fake_user32), \
            mock.patch.object(clipboard_monitor, "kernel32", fake_kernel32), \
            self.assertLogs("app.clipboard_monitor", level="ERROR"):
            monitor._run()

        self.assertFalse(monitor.listener_registered)
        self.assertEqual(1400, monitor.startup_error_code)
        self.assertEqual([], fake_user32.remove_listener_calls)
        self.assertEqual([], fake_user32.destroy_calls)
        self.assertEqual([("ClipboardHistoryMonitor", 654)], fake_user32.unregister_calls)


class ClipboardMonitorCloseTests(unittest.TestCase):
    def setUp(self):
        self.store = mock.Mock()
        self.status = mock.Mock()
        self.timers = FakeTimerFactory()
        self.monitor = ClipboardMonitor(self.store, on_status=self.status, timer_factory=self.timers)
        clipboard = clipboard_monitor.win32clipboard
        self.enterContext(mock.patch.object(clipboard, "OpenClipboard"))
        self.close = self.enterContext(mock.patch.object(
            clipboard, "CloseClipboard",
            side_effect=pywintypes.error(winerror.ERROR_CLIPBOARD_NOT_OPEN, "CloseClipboard", "synthetic"),
        ))
        self.available = self.enterContext(mock.patch.object(
            clipboard, "IsClipboardFormatAvailable", side_effect=lambda fmt: fmt == clipboard.CF_UNICODETEXT,
        ))
        self.get_data = self.enterContext(mock.patch.object(
            clipboard, "GetClipboardData", return_value="synthetic text",
        ))
        self.sequence = self.enterContext(mock.patch.object(
            clipboard_monitor.user32, "GetClipboardSequenceNumber", return_value=42,
        ))

    def test_already_closed_after_success_keeps_verified_copy_and_clears_error(self):
        self.monitor._clipboard_read_issue = CLIPBOARD_READ_ERROR
        self.monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
        self.store.assert_called_once_with("synthetic text", "text")
        self.status.assert_called_once_with(clipboard_monitor.CLIPBOARD_READ_KEY, None, None, None)
        self.close.assert_called_once_with()
        self.assertEqual([], self.timers.timers)

    def test_repeated_already_closed_updates_reach_history_once_each(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        self.monitor.on_new_content = db.add_entry
        for sequence, text in ((42, "first"), (43, "second"), (44, "third")):
            self.sequence.return_value = sequence
            self.get_data.return_value = text
            self.monitor._read_clipboard()
        self.assertEqual(["third", "second", "first"], [row["preview"] for row in db.get_history()])
        self.assertEqual(3, self.close.call_count)
        self.status.assert_not_called()

    def test_changed_sequence_discards_stale_copy_and_rechecks_policy_on_retry(self):
        self.sequence.side_effect = [42, 43, 43, 43]
        self.monitor._read_clipboard()
        self.store.assert_not_called()
        self.assertEqual(1, len(self.timers.timers))
        self.available.side_effect = lambda fmt: fmt == clipboard_monitor.EXCLUDE_HISTORY_FORMAT
        self.timers.timers[0].callback()
        self.store.assert_not_called()
        self.get_data.assert_called_once()
        self.status.assert_not_called()
        self.assertEqual(1, len(self.timers.timers))

    def test_unverified_close_retries_are_bounded(self):
        self.sequence.return_value = 0
        self.monitor._read_clipboard()
        for index in range(len(clipboard_monitor.CLIPBOARD_RETRY_DELAYS)):
            self.assertEqual(index + 1, len(self.timers.timers))
            self.timers.timers[index].callback()
        self.assertEqual(len(clipboard_monitor.CLIPBOARD_RETRY_DELAYS), len(self.timers.timers))
        self.store.assert_not_called()
        self.assertEqual("Clipboard busy", self.status.call_args.args[1])

    def test_lost_access_during_read_retries_without_accepting_partial_data(self):
        self.get_data.side_effect = [
            pywintypes.error(winerror.ERROR_CLIPBOARD_NOT_OPEN, "GetClipboardData", "synthetic"),
            "synthetic retry",
        ]
        self.monitor._read_clipboard()
        self.store.assert_not_called()
        self.assertEqual(1, len(self.timers.timers))
        self.timers.timers[0].callback()
        self.store.assert_called_once_with("synthetic retry", "text")
        self.status.assert_not_called()

    def test_other_read_and_close_errors_still_report_failure(self):
        for failing_call in (self.get_data, self.close):
            with self.subTest(call=failing_call):
                failing_call.side_effect = pywintypes.error(winerror.ERROR_ACCESS_DENIED, "synthetic", "denied")
                with self.assertLogs("app.clipboard_monitor", level="ERROR"):
                    self.assertEqual(CLIPBOARD_READ_ERROR, self.monitor._read_clipboard_once())
                failing_call.side_effect = None
                self.store.assert_not_called()


class ClipboardMonitorRetryTests(unittest.TestCase):
    def test_delayed_retries_replace_stale_status_when_failure_changes(self):
        timers = FakeTimerFactory()
        status = mock.Mock()
        busy = [CLIPBOARD_READ_BUSY] * (len(clipboard_monitor.CLIPBOARD_RETRY_DELAYS) + 1)
        monitor = RetryMonitor(
            [CLIPBOARD_READ_ERROR, *busy, CLIPBOARD_READ_ERROR, CLIPBOARD_READ_OK],
            timer_factory=timers, on_status=status,
        )
        monitor._read_clipboard()
        monitor._read_clipboard()
        for index in range(len(clipboard_monitor.CLIPBOARD_RETRY_DELAYS)):
            timers.timers[index].callback()
        monitor._read_clipboard()
        monitor._read_clipboard()
        self.assertEqual(
            ["Clipboard read failed", "Clipboard busy", "Clipboard read failed", None],
            [call.args[1] for call in status.call_args_list],
        )

    def test_failed_timer_start_releases_slot_before_reporting(self):
        broken = mock.Mock()
        broken.start.side_effect = RuntimeError("no worker")
        status = mock.Mock()
        monitor = RetryMonitor([CLIPBOARD_READ_BUSY], timer_factory=lambda *_: broken, on_status=status)
        status.side_effect = lambda *_: self.assertFalse(monitor._retry_lock.locked())
        monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
        self.assertIsNone(monitor._retry_timer)
        self.assertEqual("Clipboard read failed", status.call_args.args[1])

    def test_paste_during_busy_initial_read_cannot_start_a_new_retry(self):
        timer_factory = FakeTimerFactory()
        monitor = ClipboardMonitor(lambda *_args: None, timer_factory=timer_factory)

        def become_busy(**_kwargs):
            monitor.set_ignore_next()
            return CLIPBOARD_READ_BUSY

        with mock.patch.object(monitor, "_read_clipboard_once", side_effect=become_busy):
            monitor._read_clipboard()

        self.assertEqual([], timer_factory.timers)

    def test_slow_storage_callback_does_not_block_paste_suppression(self):
        entered = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()

        def store_slowly(_content, _kind):
            entered.set()
            release.wait(2)

        monitor = ClipboardMonitor(store_slowly)

        def begin_paste():
            monitor.set_ignore_next()
            cancelled.set()

        reader = threading.Thread(target=monitor._read_clipboard_once)
        paste = threading.Thread(target=begin_paste)
        with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=lambda fmt: fmt == clipboard_monitor.win32clipboard.CF_UNICODETEXT), \
            mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", return_value="synthetic slow-store fixture"):
            try:
                reader.start()
                self.assertTrue(entered.wait(1))
                paste.start()
                self.assertTrue(cancelled.wait(0.5), "Paste suppression waited for the storage callback")
            finally:
                release.set()
                reader.join(2)
                if paste.ident is not None:
                    paste.join(2)

    def test_ignored_paste_update_drains_pending_retry_before_cancelling(self):
        # prepare_write takes a last-chance read of the pending foreign
        # update before cancelling: the retry must not silently drop it.
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor([CLIPBOARD_READ_BUSY, CLIPBOARD_READ_OK], timer_factory=timer_factory)
        monitor._read_clipboard()
        timer = timer_factory.timers[0]

        monitor.prepare_write()
        monitor.set_ignore_next()
        monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
        timer.callback()

        self.assertTrue(timer.cancelled)
        self.assertEqual(2, monitor.read_calls)

    def test_cancelled_timer_cannot_clear_or_replace_a_newer_retry(self):
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor([CLIPBOARD_READ_BUSY] * 3, timer_factory=timer_factory)
        monitor._read_clipboard()
        first = timer_factory.timers[0]
        monitor._read_clipboard()
        second = timer_factory.timers[1]

        first.callback()

        self.assertEqual(2, monitor.read_calls)
        self.assertIs(second, monitor._retry_timer)
        self.assertEqual(2, len(timer_factory.timers))

    def test_paste_during_image_conversion_invalidates_pending_capture(self):
        callback = mock.Mock()
        monitor = ClipboardMonitor(callback)

        def start_paste(_dib):
            monitor.set_ignore_next()
            return b"synthetic PNG"

        with mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"), \
            mock.patch.object(clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable", side_effect=[False, False, False, False, True]), \
            mock.patch.object(clipboard_monitor.win32clipboard, "GetClipboardData", return_value=make_dib(32, 24)), \
            mock.patch.object(monitor, "_process_dib_image", side_effect=start_paste):
            monitor._read_clipboard_once()

        callback.assert_not_called()

    def test_read_clipboard_success_clears_active_clipboard_issue(self):
        statuses = []
        monitor = RetryMonitor(
            [CLIPBOARD_READ_OK],
            on_status=lambda *args: statuses.append(args),
        )
        monitor._clipboard_read_issue = CLIPBOARD_READ_ERROR

        monitor._read_clipboard()

        self.assertEqual([(clipboard_monitor.CLIPBOARD_READ_KEY, None, None, None)], statuses)
        self.assertFalse(monitor._clipboard_read_issue)

    def test_error_read_activates_clipboard_issue(self):
        statuses = []
        monitor = RetryMonitor(
            [CLIPBOARD_READ_ERROR],
            on_status=lambda *args: statuses.append(args),
        )

        monitor._read_clipboard()

        self.assertTrue(monitor._clipboard_read_issue)
        self.assertEqual(1, len(statuses))
        self.assertEqual(clipboard_monitor.CLIPBOARD_READ_KEY, statuses[0][0])
        self.assertEqual("Clipboard read failed", statuses[0][1])

    def test_error_retry_activates_clipboard_issue(self):
        statuses = []
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor(
            [CLIPBOARD_READ_BUSY, CLIPBOARD_READ_ERROR],
            on_status=lambda *args: statuses.append(args),
            timer_factory=timer_factory,
        )

        monitor._read_clipboard()
        timer_factory.timers[0].callback()

        self.assertTrue(monitor._clipboard_read_issue)
        self.assertEqual(1, len(statuses))
        self.assertEqual(clipboard_monitor.CLIPBOARD_READ_KEY, statuses[0][0])
        self.assertEqual("Clipboard read failed", statuses[0][1])

    def test_busy_read_schedules_one_retry_timer(self):
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor(
            [CLIPBOARD_READ_BUSY],
            timer_factory=timer_factory,
        )

        monitor._read_clipboard()
        monitor._schedule_clipboard_retry(0)

        self.assertEqual(1, len(timer_factory.timers))
        self.assertEqual(clipboard_monitor.CLIPBOARD_RETRY_DELAYS[0], timer_factory.timers[0].delay)
        self.assertTrue(timer_factory.timers[0].started)
        self.assertTrue(timer_factory.timers[0].daemon)

    def test_immediate_success_does_not_schedule_retry(self):
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor(
            [CLIPBOARD_READ_OK],
            timer_factory=timer_factory,
        )

        monitor._read_clipboard()

        self.assertEqual(1, monitor.read_calls)
        self.assertEqual([], timer_factory.timers)

    def test_retry_success_clears_issue_and_does_not_schedule_more(self):
        statuses = []
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor(
            [CLIPBOARD_READ_BUSY, CLIPBOARD_READ_OK],
            on_status=lambda *args: statuses.append(args),
            timer_factory=timer_factory,
        )
        monitor._clipboard_read_issue = CLIPBOARD_READ_ERROR

        monitor._read_clipboard()
        timer_factory.timers[0].callback()

        self.assertEqual(2, monitor.read_calls)
        self.assertEqual([(clipboard_monitor.CLIPBOARD_READ_KEY, None, None, None)], statuses)
        self.assertFalse(monitor._clipboard_read_issue)
        self.assertEqual(1, len(timer_factory.timers))

    def test_exhausted_retries_set_issue_once_and_throttle_logs(self):
        statuses = []
        monitor = RetryMonitor(
            [CLIPBOARD_READ_BUSY],
            on_status=lambda *args: statuses.append(args),
        )
        monitor._last_clipboard_warning = 0

        with mock.patch.object(clipboard_monitor._time, "time", return_value=1000), \
            self.assertLogs("app.clipboard_monitor", level="WARNING") as logs:
            monitor._schedule_clipboard_retry(len(clipboard_monitor.CLIPBOARD_RETRY_DELAYS))
            monitor._schedule_clipboard_retry(len(clipboard_monitor.CLIPBOARD_RETRY_DELAYS))

        self.assertEqual(1, len(statuses))
        self.assertEqual(clipboard_monitor.CLIPBOARD_READ_KEY, statuses[0][0])
        self.assertEqual("Clipboard busy", statuses[0][1])
        self.assertEqual(1, len(logs.output))

    def test_new_update_and_stop_cancel_pending_retry(self):
        timer_factory = FakeTimerFactory()
        monitor = RetryMonitor(
            [CLIPBOARD_READ_BUSY, CLIPBOARD_READ_BUSY],
            timer_factory=timer_factory,
        )

        monitor._read_clipboard()
        first_timer = timer_factory.timers[0]
        monitor._read_clipboard()
        self.assertTrue(first_timer.cancelled)
        self.assertEqual(2, len(timer_factory.timers))

        second_timer = timer_factory.timers[1]
        # This synthetic monitor never starts its native message thread.
        monitor._ready.set()
        monitor.stop(timeout=0)
        self.assertTrue(second_timer.cancelled)
        self.assertFalse(monitor._running.is_set())
        second_timer.callback()
        self.assertEqual(2, monitor.read_calls)
        self.assertEqual(2, len(timer_factory.timers))


class ClipboardMonitorOwnSequenceTests(unittest.TestCase):
    def test_sequence_match_consumes_own_update_and_foreign_records(self):
        recorded = []
        monitor = ClipboardMonitor(lambda content, kind: recorded.append((content, kind)))
        monitor.set_ignore_next()
        monitor.set_own_sequence(100)
        with mock.patch.object(clipboard_monitor, "user32") as fake_user32:
            fake_user32.GetClipboardSequenceNumber.return_value = 100
            with mock.patch.object(monitor, "_read_clipboard") as read:
                monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
                read.assert_not_called()
            fake_user32.GetClipboardSequenceNumber.return_value = 101
            with mock.patch.object(monitor, "_read_clipboard") as read_foreign:
                monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
                read_foreign.assert_called_once_with()
        self.assertEqual([], recorded)

    def test_two_verified_sequences_both_consumed(self):
        monitor = ClipboardMonitor(lambda *_args: None)
        monitor.set_ignore_next()
        monitor.set_own_sequence(100)
        monitor.set_ignore_next()
        monitor.set_own_sequence(101)
        with mock.patch.object(clipboard_monitor, "user32") as fake_user32:
            fake_user32.GetClipboardSequenceNumber.return_value = 101
            with mock.patch.object(monitor, "_read_clipboard") as read:
                monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
                monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
                read.assert_not_called()

    def test_unverified_write_keeps_single_consume(self):
        monitor = ClipboardMonitor(lambda *_args: None)
        monitor.set_ignore_next()
        with mock.patch.object(clipboard_monitor, "user32") as fake_user32:
            fake_user32.GetClipboardSequenceNumber.return_value = 999
            with mock.patch.object(monitor, "_read_clipboard") as read:
                monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
                read.assert_not_called()
                monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
                read.assert_called_once_with()

    def test_stop_clears_thread_id_and_skips_dead_post(self):
        monitor = ClipboardMonitor(lambda *_args: None)
        monitor._thread_id = 424242
        monitor._thread = mock.Mock()
        monitor._thread.is_alive.return_value = False
        monitor._ready.set()
        with mock.patch.object(clipboard_monitor.user32, "PostThreadMessageW") as post:
            monitor.stop(timeout=0)
            post.assert_not_called()
        self.assertIsNone(monitor._thread_id)
        monitor._thread.join.assert_not_called()

    def test_stop_waits_for_startup_before_quitting_and_joining_live_thread(self):
        monitor = ClipboardMonitor(lambda *_args: None)
        monitor._thread_id = 424242
        monitor._thread = mock.Mock()
        monitor._thread.is_alive.return_value = True
        monitor._ready = mock.Mock()

        def post_quit(thread_id, message, wparam, lparam):
            monitor._ready.wait.assert_called_once_with(timeout=1)
            self.assertIsNone(monitor._thread_id)
            self.assertFalse(monitor._running.is_set())
            monitor._thread.join.assert_not_called()
            self.assertEqual((424242, clipboard_monitor.WM_QUIT, 0, 0),
                             (thread_id, message, wparam, lparam))

        with mock.patch.object(clipboard_monitor.user32, "PostThreadMessageW",
                               side_effect=post_quit) as post:
            monitor.stop(timeout=0.25)
        post.assert_called_once()
        monitor._thread.join.assert_called_once_with(0.25)


class ClipboardMonitorPrePasteReadTests(unittest.TestCase):
    """prepare_write must rescue a retry-pending foreign copy."""

    def test_rescue_updates_read_status_on_success_and_error(self):
        status = mock.Mock()
        monitor = RetryMonitor(
            [CLIPBOARD_READ_ERROR, CLIPBOARD_READ_BUSY, CLIPBOARD_READ_OK,
             CLIPBOARD_READ_BUSY, CLIPBOARD_READ_ERROR],
            timer_factory=FakeTimerFactory(), on_status=status,
        )
        monitor._read_clipboard()
        monitor._read_clipboard()
        monitor.prepare_write()
        monitor._read_clipboard()
        monitor.prepare_write()
        self.assertEqual(
            ["Clipboard read failed", None, "Clipboard read failed"],
            [call.args[1] for call in status.call_args_list],
        )

    def test_rescue_success_cannot_clear_a_newer_error(self):
        status = mock.Mock()
        monitor = ClipboardMonitor(mock.Mock(), timer_factory=FakeTimerFactory(), on_status=status)
        monitor._schedule_clipboard_retry(0)

        def finish_after_new_update(expected_generation):
            with mock.patch.object(monitor, "_read_clipboard_once", return_value=CLIPBOARD_READ_ERROR):
                monitor._read_clipboard()
            return CLIPBOARD_READ_OK

        with mock.patch.object(monitor, "_read_clipboard_once", side_effect=finish_after_new_update):
            monitor.prepare_write()
        self.assertEqual(["Clipboard read failed"], [call.args[1] for call in status.call_args_list])

    def make_monitor(self, captured, busy_opens=3):
        opens = []

        def fake_open():
            opens.append(1)
            if len(opens) <= busy_opens:
                raise RuntimeError("SYNTH busy clipboard")

        patches = (
            mock.patch.object(clipboard_monitor.win32clipboard, "OpenClipboard", side_effect=fake_open),
            mock.patch.object(clipboard_monitor.win32clipboard, "CloseClipboard"),
            mock.patch.object(
                clipboard_monitor.win32clipboard, "IsClipboardFormatAvailable",
                side_effect=lambda fmt: fmt == clipboard_monitor.win32clipboard.CF_UNICODETEXT,
            ),
        )
        return patches

    def test_pre_paste_rescue_does_not_read_after_pause_invalidates_retry(self):
        timers = FakeTimerFactory()
        monitor = ClipboardMonitor(mock.Mock(), timer_factory=timers)
        monitor._schedule_clipboard_retry(0)
        timers.timers[0].cancel = monitor.cancel_pending_read
        with mock.patch.object(clipboard_monitor, "win32clipboard") as cb:
            monitor.prepare_write()
        cb.OpenClipboard.assert_not_called()

    def test_pending_foreign_copy_is_recorded_before_own_write(self):
        captured = []
        timer_factory = FakeTimerFactory()
        monitor = ClipboardMonitor(lambda content, kind: captured.append((content, kind)),
                                   timer_factory=timer_factory)
        patches = self.make_monitor(captured)
        for patch in patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in patches])
        with mock.patch.object(
            clipboard_monitor.win32clipboard, "GetClipboardData", return_value="SYNTH-B foreign",
        ):
            monitor._read_clipboard()  # busy -> retry armed
            self.assertEqual(1, len(timer_factory.timers))
            timer = timer_factory.timers[0]

            monitor.prepare_write()
            monitor.set_ignore_next()  # last-chance read, then suppress own write
            monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)
            timer.callback()  # stale generation: no-op

        self.assertEqual([("SYNTH-B foreign", "text")], captured)
        self.assertTrue(timer.cancelled)

    def test_failed_paste_rearms_pending_busy_copy_without_resetting_budget(self):
        from app.paste_engine import PasteEngine

        timers = FakeTimerFactory()
        store = mock.Mock()
        monitor = ClipboardMonitor(store, timer_factory=timers)
        monitor._schedule_clipboard_retry(1)
        with mock.patch.object(monitor, "_try_open_clipboard", side_effect=[False, True]), \
                mock.patch("app.paste_engine._open_clipboard_retry", return_value=False), \
                mock.patch.object(clipboard_monitor, "win32clipboard") as cb:
            cb.CF_UNICODETEXT = 13
            cb.IsClipboardFormatAvailable.side_effect = lambda fmt: fmt == 13
            cb.GetClipboardData.return_value = "external fixture"
            self.assertFalse(PasteEngine().paste("selection", monitor=monitor).clipboard_set)
            self.assertEqual(2, len(timers.timers))
            self.assertEqual(timers.timers[0].delay, timers.timers[1].delay)
            timers.timers[0].callback()
            store.assert_not_called()
            timers.timers[1].callback()
        store.assert_called_once_with("external fixture", "text")

    def test_successful_write_cancels_still_busy_foreign_retry(self):
        captured = []
        timer_factory = FakeTimerFactory()
        monitor = ClipboardMonitor(lambda content, kind: captured.append((content, kind)),
                                   timer_factory=timer_factory)
        patches = self.make_monitor(captured, busy_opens=10 ** 9)
        for patch in patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in patches])
        with mock.patch.object(
            clipboard_monitor.win32clipboard, "GetClipboardData", return_value="SYNTH-B foreign",
        ):
            monitor._read_clipboard()
            monitor.prepare_write()
            monitor.set_ignore_next()
            self.assertTrue(timer_factory.timers[1].cancelled)
            monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)

        self.assertEqual([], captured)

    def test_no_pending_retry_means_no_extra_read(self):
        # Without a pending retry the clipboard holds already recorded
        # content (or our previous paste): re-reading would resurrect it.
        captured = []
        monitor = ClipboardMonitor(lambda content, kind: captured.append((content, kind)))
        patches = self.make_monitor(captured, busy_opens=0)
        for patch in patches:
            patch.start()
        self.addCleanup(lambda: [patch.stop() for patch in patches])
        with mock.patch.object(
            clipboard_monitor.win32clipboard, "GetClipboardData", return_value="SYNTH-E previous paste",
        ):
            monitor.prepare_write()
            monitor.set_ignore_next()
            monitor._wnd_proc(0, clipboard_monitor.WM_CLIPBOARDUPDATE, 0, 0)

        self.assertEqual([], captured)


if __name__ == "__main__":
    unittest.main()
