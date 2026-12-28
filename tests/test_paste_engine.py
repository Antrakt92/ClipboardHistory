import io
import unittest
from unittest import mock

import pywintypes
import winerror
from PIL import Image

from app import paste_engine
from app.paste_engine import PasteCompletion, PasteEngine


def make_completion(success=True, sent=None):
    expected = paste_engine.EXPECTED_INPUT_COUNT
    sent = expected if sent is None and success else sent
    if sent is None:
        sent = expected - 1
    return PasteCompletion(
        target_hwnd=123,
        target_valid=True,
        focus_attempted=True,
        focus_succeeded=True,
        focus_error=None,
        send_input_count=sent,
        expected_input_count=expected,
        send_error=None if success else 5,
        success=success,
    )


class SyncThreadFactory:
    def __init__(self):
        self.created = []

    def __call__(self, target, args=(), daemon=None):
        thread = SyncThread(target, args, daemon)
        self.created.append(thread)
        return thread


class SyncThread:
    def __init__(self, target, args, daemon):
        self.target = target
        self.args = args
        self.daemon = daemon
        self.started = False

    def start(self):
        self.started = True
        self.target(*self.args)


class FakeMonitor:
    def __init__(self):
        self.set_calls = 0
        self.clear_calls = 0
        self.own_sequences = []

    def prepare_write(self):
        pass

    def set_ignore_next(self):
        self.set_calls += 1

    def clear_ignore(self):
        self.clear_calls += 1

    def set_own_sequence(self, sequence):
        self.own_sequences.append(sequence)


class StubPasteEngine(PasteEngine):
    def __init__(self, completion=None, thread_factory=None):
        super().__init__(thread_factory=thread_factory)
        self.completion = completion or make_completion()
        self.focus_calls = []

    def _set_clipboard_text(self, content, request, monitor):
        return paste_engine.ClipboardWriteResult(True, 77)

    def _focus_and_press(self, target_hwnd, expected_sequence=None, request=None):
        self.focus_calls.append(target_hwnd)
        return self.completion


class FakeUser32:
    def __init__(self, send_count, set_foreground=True, is_window=True, foreground=100):
        self.send_count = send_count
        self.set_foreground = set_foreground
        self.is_window = is_window
        self.foreground = foreground
        self.send_calls = 0

    def IsWindow(self, hwnd):
        return self.is_window

    def SetForegroundWindow(self, hwnd):
        return self.set_foreground

    def GetForegroundWindow(self):
        return self.foreground

    def GetAsyncKeyState(self, key):
        return 0

    def SendInput(self, expected, inputs, input_size):
        self.send_calls += 1
        return self.send_count


class FakeKernel32:
    def __init__(self, error=123):
        self.error = error

    def GetLastError(self):
        return self.error


class PasteEngineTests(unittest.TestCase):
    def test_delayed_worker_does_not_activate_target_after_a_foreign_copy(self):
        engine = PasteEngine()
        request = engine.begin_request()
        user = FakeUser32(send_count=4)
        user.GetClipboardSequenceNumber = mock.Mock(return_value=53)
        user.SetForegroundWindow = mock.Mock(return_value=True)
        seen = []
        with mock.patch.object(paste_engine, "user32", user), mock.patch.object(paste_engine.time, "sleep"):
            engine._run_paste_worker(100, seen.append, 52, request)
        user.SetForegroundWindow.assert_not_called()
        self.assertEqual(0, user.send_calls)
        self.assertEqual("clipboard_changed", seen[0].reason)

    def setUp(self):
        self.sequence = self.enterContext(mock.patch.object(
            paste_engine.user32, "GetClipboardSequenceNumber", return_value=51,
        ))

    def test_first_selection_after_sign_in_can_initialize_an_empty_clipboard(self):
        self.sequence.return_value = 0
        worker = mock.Mock()
        monitor = FakeMonitor()
        with mock.patch.object(paste_engine, "win32clipboard") as cb, \
                mock.patch.object(paste_engine, "_count_formats", return_value=0), \
                mock.patch.object(paste_engine.kernel32, "GlobalSize", return_value=24):
            cb.SetClipboardText.side_effect = lambda *_: setattr(self.sequence, "return_value", 2)
            cb.GetClipboardData.return_value = "fixture"
            result = PasteEngine(worker).paste("fixture", monitor=monitor)
        self.assertTrue(result.started)
        self.assertEqual([2], monitor.own_sequences)
        cb.GetClipboardData.assert_called_once()
        worker.return_value.start.assert_called_once()

    def test_zero_initial_sequence_does_not_authorize_overwriting_unverified_data(self):
        for counts, sequences in [
            ([1], [0]), ([0, 1], [0, 0]), ([0, 0, 1], [0, 0, 0]),
            ([0], [0, 1]), ([0, 0], [0, 0, 1]),
        ]:
            with self.subTest(counts=counts, sequences=sequences), \
                    mock.patch.object(paste_engine, "win32clipboard") as cb, \
                    mock.patch.object(paste_engine, "_count_formats", side_effect=counts):
                self.sequence.side_effect = sequences
                result = PasteEngine(mock.Mock()).paste("fixture")
                self.assertFalse(result.started)
                self.assertFalse(result.clipboard_set)
                cb.EmptyClipboard.assert_not_called()

    def test_format_count_failure_is_not_an_empty_clipboard(self):
        def unavailable():
            paste_engine.ctypes.set_last_error(5)
            return 0

        self.sequence.return_value = 0
        with mock.patch.object(paste_engine, "win32clipboard") as cb, \
                mock.patch.object(paste_engine, "_count_formats", side_effect=unavailable):
            result = PasteEngine(mock.Mock()).paste("fixture")
        self.assertEqual("clipboard_verification_failed", result.reason)
        cb.EmptyClipboard.assert_not_called()

    def test_first_write_still_requires_verified_nonzero_sequence_before_input(self):
        self.sequence.return_value = 0
        worker = mock.Mock()
        with mock.patch.object(paste_engine, "win32clipboard") as cb, \
                mock.patch.object(paste_engine, "_count_formats", return_value=0), \
                mock.patch.object(paste_engine.kernel32, "GlobalSize", return_value=24):
            cb.GetClipboardData.return_value = "fixture"
            result = PasteEngine(worker).paste("fixture")
        self.assertTrue(result.clipboard_set)
        self.assertEqual("clipboard_verification_failed", result.reason)
        worker.assert_not_called()

    def test_copy_during_conversion_is_not_suppressed_or_overwritten(self):
        monitor = FakeMonitor()
        engine = PasteEngine(thread_factory=mock.Mock())

        def copy_during_decode(_png):
            self.assertEqual(0, monitor.set_calls)
            self.sequence.return_value = 52
            return b"fixture"

        with mock.patch.object(paste_engine, "_stored_png_to_dib", side_effect=copy_during_decode), \
                mock.patch.object(paste_engine, "win32clipboard") as cb:
            result = engine.paste("", "image", image_data=b"fixture", monitor=monitor)
        self.assertEqual("clipboard_changed", result.reason)
        cb.EmptyClipboard.assert_not_called()
        self.assertEqual(0, monitor.set_calls)

    def test_copy_while_opening_cancels_before_empty(self):
        monitor = FakeMonitor()
        with mock.patch.object(paste_engine, "win32clipboard") as cb:
            cb.OpenClipboard.side_effect = lambda: setattr(self.sequence, "return_value", 52)
            result = PasteEngine(thread_factory=mock.Mock()).paste("fixture", monitor=monitor)
        self.assertEqual("clipboard_changed", result.reason)
        self.assertEqual(0, monitor.set_calls)
        cb.EmptyClipboard.assert_not_called()
        cb.CloseClipboard.assert_called_once()

    def test_old_selection_cannot_start_after_later_selection_or_shutdown(self):
        engine = PasteEngine()
        first = engine.begin_request()
        second = engine.begin_request()
        with mock.patch.object(paste_engine, "win32clipboard") as cb:
            self.assertEqual("superseded", engine.paste("old", request=first).reason)
            engine.stop()
            self.assertEqual("superseded", engine.paste("late", request=second).reason)
            self.assertEqual("superseded", engine.paste("stopped").reason)
            cb.OpenClipboard.assert_not_called()

    def test_cancel_during_paste_delay_blocks_send(self):
        for cancel in ("begin_request", "stop"):
            engine = PasteEngine()
            user = FakeUser32(send_count=4)
            user.GetClipboardSequenceNumber = mock.Mock(return_value=51)
            action = getattr(engine, cancel)
            with self.subTest(cancel=cancel), mock.patch.object(paste_engine, "user32", user), \
                    mock.patch.object(paste_engine.time, "sleep", side_effect=lambda _, action=action: action()):
                result = engine._focus_and_press(100, 51, engine.begin_request())
            self.assertEqual("superseded", result.reason)
            self.assertEqual(0, user.send_calls)

    def test_worker_start_failure_preserves_successful_copy(self):
        factory = mock.Mock()
        factory.return_value.start.side_effect = RuntimeError("thread unavailable")
        self.sequence.return_value = 77
        with self.assertLogs("app.paste_engine", level="WARNING"):
            result = StubPasteEngine(thread_factory=factory).paste("fixture")
        self.assertTrue(result.clipboard_set)
        self.assertFalse(result.started)
        self.assertEqual("worker_unavailable", result.reason)

    def test_failed_close_after_write_keeps_suppression_and_cancels_input(self):
        monitor = FakeMonitor()
        worker = mock.Mock()
        with mock.patch.object(paste_engine, "win32clipboard") as cb:
            cb.CloseClipboard.side_effect = pywintypes.error(
                winerror.ERROR_CLIPBOARD_NOT_OPEN, "CloseClipboard", "synthetic",
            )
            result = PasteEngine(worker).paste("fixture", monitor=monitor)
        cb.SetClipboardText.assert_called_once()
        self.assertTrue(result.clipboard_set)
        self.assertFalse(result.started)
        self.assertEqual("clipboard_verification_failed", result.reason)
        self.assertEqual((1, 0), (monitor.set_calls, monitor.clear_calls))
        worker.assert_not_called()

    def test_held_modifier_does_not_send_another_shortcut(self):
        for key in (0x10, 0x11, 0x12, 0x5B, 0x5C):
            with self.subTest(key=key):
                fake_user32 = FakeUser32(send_count=4)
                fake_user32.GetAsyncKeyState = lambda vk, held=key: 0x8000 if vk == held else 0
                with mock.patch.object(paste_engine, "user32", fake_user32), \
                    mock.patch.object(paste_engine.time, "sleep"), \
                    mock.patch.object(paste_engine.time, "monotonic", side_effect=[0, 1]):
                    completion = PasteEngine()._focus_and_press(100)
                self.assertFalse(completion.success)
                self.assertEqual(0, fake_user32.send_calls)

    def test_modifier_release_allows_paste_without_releasing_user_keys(self):
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.GetAsyncKeyState = mock.Mock(return_value=0x8000)

        def release_keys(delay):
            if delay != 0.15:
                fake_user32.GetAsyncKeyState.return_value = 0

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep", side_effect=release_keys) as sleep:
            completion = PasteEngine()._focus_and_press(100)
        self.assertTrue(completion.success)
        self.assertEqual(1, fake_user32.send_calls)
        self.assertGreater(len(sleep.call_args_list), 1)

    def test_clipboard_change_while_waiting_for_modifiers_cancels_paste(self):
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.GetAsyncKeyState = mock.Mock(return_value=0x8000)
        fake_user32.GetClipboardSequenceNumber = mock.Mock(return_value=77)

        def release_and_copy(delay):
            if delay != 0.15:
                fake_user32.GetAsyncKeyState.return_value = 0
                fake_user32.GetClipboardSequenceNumber.return_value = 78

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep", side_effect=release_and_copy):
            completion = PasteEngine()._focus_and_press(100, expected_sequence=77)
        self.assertFalse(completion.success)
        self.assertEqual(0, fake_user32.send_calls)

    def test_image_write_verifies_original_dib_after_close(self):
        image = Image.new("RGB", (4, 4), (32, 64, 96))
        with io.BytesIO() as buffer:
            image.save(buffer, format="PNG")
            png = buffer.getvalue()
        image.close()
        state = {"dib": None, "sequence": 100, "closed": False}

        def set_data(content_format, data):
            self.assertEqual(paste_engine.win32clipboard.CF_DIB, content_format)
            state["dib"] = data

        def close_clipboard():
            if not state["closed"]:
                state["sequence"] += 1
                state["closed"] = True

        with mock.patch("app.config.MAX_IMAGE_BYTES", len(png)), \
            mock.patch("app.config.MAX_IMAGE_PIXELS", 16), \
            mock.patch.object(paste_engine, "_open_clipboard_retry", return_value=True), \
            mock.patch.object(paste_engine.win32clipboard, "EmptyClipboard"), \
            mock.patch.object(paste_engine.win32clipboard, "SetClipboardData", side_effect=set_data), \
            mock.patch.object(paste_engine.win32clipboard, "CloseClipboard", side_effect=close_clipboard), \
            mock.patch.object(paste_engine.win32clipboard, "IsClipboardFormatAvailable", return_value=True), \
            mock.patch.object(paste_engine.win32clipboard, "GetClipboardDataHandle", return_value=123), \
            mock.patch.object(paste_engine.kernel32, "GlobalSize", side_effect=lambda _handle: len(state["dib"]) + 16), \
            mock.patch.object(paste_engine.win32clipboard, "GetClipboardData", side_effect=lambda _fmt: state["dib"]), \
            mock.patch.object(paste_engine.user32, "GetClipboardSequenceNumber", side_effect=lambda: state["sequence"]):
            engine = PasteEngine()
            result = engine._set_clipboard_image(png, engine.begin_request(), None)

        self.assertTrue(result.clipboard_set)
        self.assertEqual(101, result.sequence)
        self.assertTrue(state["dib"])

    def test_text_write_verifies_payload_and_captures_sequence_after_write_close(self):
        events = []
        sequence = [77]

        def close_clipboard():
            if "close" not in events:
                sequence[0] += 1  # Windows synthesizes formats on the first close.
            events.append("close")

        with mock.patch.object(paste_engine, "_open_clipboard_retry", side_effect=lambda **kwargs: events.append("open") or True), \
            mock.patch.object(paste_engine.win32clipboard, "EmptyClipboard"), \
            mock.patch.object(paste_engine.win32clipboard, "SetClipboardText", side_effect=lambda *args: events.append("write")), \
            mock.patch.object(paste_engine.win32clipboard, "CloseClipboard", side_effect=close_clipboard), \
            mock.patch.object(paste_engine.win32clipboard, "IsClipboardFormatAvailable", return_value=True), \
            mock.patch.object(paste_engine.win32clipboard, "GetClipboardDataHandle", return_value=123), \
            mock.patch.object(paste_engine.kernel32, "GlobalSize", return_value=100), \
            mock.patch.object(paste_engine.win32clipboard, "GetClipboardData", side_effect=lambda _fmt: events.append("read") or "synthetic fixture"), \
            mock.patch.object(paste_engine.user32, "GetClipboardSequenceNumber", side_effect=lambda: events.append("sequence") or sequence[0]):
            engine = PasteEngine()
            result = engine._set_clipboard_text("synthetic fixture", engine.begin_request(), None)

        self.assertTrue(result.clipboard_set)
        self.assertEqual(78, result.sequence)
        self.assertEqual(["sequence", "sequence", "open", "sequence", "write", "close", "open", "read", "sequence", "close"], events)

    def test_readback_mismatch_clears_suppression_but_busy_does_not(self):
        for readable, size, cleared in ((True, 20, 1), (False, 20, 0), (True, 1_000_000, 0)):
            with self.subTest(readable=readable, size=size):
                threads = SyncThreadFactory()
                monitor = FakeMonitor()
                engine = PasteEngine(thread_factory=threads)
                with mock.patch.object(paste_engine, "_open_clipboard_retry", side_effect=[True, readable]), \
                    mock.patch.object(paste_engine.win32clipboard, "EmptyClipboard"), \
                    mock.patch.object(paste_engine.win32clipboard, "SetClipboardText"), \
                    mock.patch.object(paste_engine.win32clipboard, "CloseClipboard"), \
                    mock.patch.object(paste_engine.win32clipboard, "IsClipboardFormatAvailable", return_value=True), \
                    mock.patch.object(paste_engine.win32clipboard, "GetClipboardDataHandle", return_value=123), \
                    mock.patch.object(paste_engine.kernel32, "GlobalSize", return_value=size), \
                    mock.patch.object(paste_engine.win32clipboard, "GetClipboardData", return_value="replacement fixture") as read:
                    result = engine.paste("selected fixture", monitor=monitor)

                self.assertTrue(result.clipboard_set)
                self.assertFalse(result.started)
                expected = "clipboard_changed" if cleared else "clipboard_verification_failed"
                self.assertEqual(expected, result.reason)
                self.assertEqual(1, monitor.set_calls)
                self.assertEqual(cleared, monitor.clear_calls)
                self.assertEqual([], threads.created)
                if not readable or size > 100_000:
                    read.assert_not_called()

    def test_readback_retries_a_transient_busy_clipboard(self):
        with mock.patch.object(paste_engine.win32clipboard, "OpenClipboard", side_effect=[RuntimeError("busy"), None]), \
            mock.patch.object(paste_engine.time, "sleep") as sleep, \
            mock.patch.object(paste_engine.win32clipboard, "IsClipboardFormatAvailable", return_value=True), \
            mock.patch.object(paste_engine.win32clipboard, "GetClipboardDataHandle", return_value=123), \
            mock.patch.object(paste_engine.kernel32, "GlobalSize", return_value=32), \
            mock.patch.object(paste_engine.win32clipboard, "GetClipboardData", return_value="fixture"), \
            mock.patch.object(paste_engine.user32, "GetClipboardSequenceNumber", return_value=77), \
            mock.patch.object(paste_engine.win32clipboard, "CloseClipboard") as close:
            sequence, foreign = PasteEngine._capture_written_sequence(paste_engine.win32clipboard.CF_UNICODETEXT, "fixture")
        self.assertEqual(77, sequence)
        self.assertFalse(foreign)
        sleep.assert_called_once_with(0.025)
        close.assert_called_once()

    def test_unchanged_clipboard_sequence_allows_paste(self):
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.GetClipboardSequenceNumber = mock.Mock(return_value=77)
        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = PasteEngine()._focus_and_press(100, expected_sequence=77)

        self.assertTrue(completion.success)
        self.assertEqual(1, fake_user32.send_calls)

    def test_clipboard_change_during_paste_delay_does_not_send_input(self):
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.GetClipboardSequenceNumber = mock.Mock(return_value=77)

        def change_clipboard(_delay):
            fake_user32.GetClipboardSequenceNumber.return_value = 78

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep", side_effect=change_clipboard):
            completion = PasteEngine()._focus_and_press(100, expected_sequence=77)

        self.assertFalse(completion.success)
        self.assertEqual(0, completion.send_input_count)
        self.assertEqual(0, fake_user32.send_calls)
        self.assertEqual("clipboard_changed", completion.reason)

    def test_clipboard_change_takes_priority_over_simultaneous_cancellation(self):
        for conflict in ("invalid_target", "focus_denied", "modifiers_held", "late_focus", "late_modifier"):
            with self.subTest(conflict=conflict):
                user = FakeUser32(send_count=4, is_window=conflict != "invalid_target",
                                  set_foreground=conflict != "focus_denied")
                samples = [77, 77, 78] if conflict.startswith("late_") else [77, 78]
                user.GetClipboardSequenceNumber = mock.Mock(side_effect=samples)
                if conflict == "late_focus":
                    user.GetForegroundWindow = mock.Mock(side_effect=[100, 200])
                if conflict == "late_modifier":
                    user.GetAsyncKeyState = mock.Mock(return_value=0x8000)
                engine = PasteEngine()
                with mock.patch.object(paste_engine, "user32", user), \
                    mock.patch.object(paste_engine, "kernel32", FakeKernel32()), \
                    mock.patch.object(paste_engine.time, "sleep"), \
                    mock.patch.object(engine, "_wait_for_modifier_release", return_value=conflict != "modifiers_held"):
                    completion = engine._focus_and_press(100, expected_sequence=77)
                self.assertFalse(completion.success)
                self.assertEqual(0, user.send_calls)
                self.assertEqual("clipboard_changed", completion.reason)
                self.assertEqual(conflict != "invalid_target", completion.target_valid)

    def test_zero_sequence_cancels_without_claiming_clipboard_changed(self):
        for samples in ([0], [77, 0], [77, 77, 0]):
            with self.subTest(samples=samples):
                user = FakeUser32(send_count=4)
                user.GetClipboardSequenceNumber = mock.Mock(side_effect=samples)
                with mock.patch.object(paste_engine, "user32", user), \
                    mock.patch.object(paste_engine.time, "sleep"):
                    completion = PasteEngine()._focus_and_press(100, expected_sequence=77)
                self.assertFalse(completion.success)
                self.assertEqual(0, user.send_calls)
                self.assertEqual("clipboard_verification_failed", completion.reason)

    def test_zero_write_sequence_never_starts_a_worker_or_confirms_ownership(self):
        threads = SyncThreadFactory()
        monitor = FakeMonitor()
        engine = PasteEngine(thread_factory=threads)
        with mock.patch.object(engine, "_set_clipboard_text", return_value=paste_engine.ClipboardWriteResult(True, 0)), \
            mock.patch.object(engine, "_focus_and_press") as press:
            result = engine.paste("synthetic text", monitor=monitor)
        self.assertTrue(result.clipboard_set)
        self.assertFalse(result.started)
        self.assertEqual("clipboard_verification_failed", result.reason)
        self.assertEqual([], threads.created)
        self.assertEqual([], monitor.own_sequences)
        self.assertEqual(0, monitor.clear_calls)
        press.assert_not_called()

    def test_clipboard_write_failure_clears_ignore_and_does_not_start_worker(self):
        threads = SyncThreadFactory()
        monitor = FakeMonitor()
        engine = PasteEngine(thread_factory=threads)

        with self.assertLogs("app.paste_engine", level="WARNING"), \
                mock.patch.object(paste_engine, "win32clipboard") as cb:
            cb.EmptyClipboard.side_effect = RuntimeError("write rejected")
            result = engine.paste("hello", monitor=monitor)

        self.assertFalse(result.clipboard_set)
        self.assertFalse(result.started)
        self.assertEqual("clipboard_write_failed", result.reason)
        self.assertEqual(1, monitor.set_calls)
        self.assertEqual(1, monitor.clear_calls)
        self.assertEqual([], threads.created)

    def test_successful_paste_starts_worker_and_calls_completion_callback(self):
        threads = SyncThreadFactory()
        completion = make_completion(success=True)
        engine = StubPasteEngine(completion=completion, thread_factory=threads)
        seen = []

        result = engine.paste("hello", target_hwnd=456, on_complete=seen.append)

        self.assertTrue(result.clipboard_set)
        self.assertTrue(result.started)
        self.assertIsNone(result.reason)
        self.assertEqual([456], engine.focus_calls)
        self.assertEqual([completion], seen)
        self.assertEqual(1, len(threads.created))
        self.assertTrue(threads.created[0].started)
        self.assertTrue(threads.created[0].daemon)

    def test_file_paths_use_text_clipboard_write(self):
        threads = SyncThreadFactory()
        engine = StubPasteEngine(thread_factory=threads)
        paths = "C:\\Synthetic\\one.txt\nC:\\Synthetic\\two.txt"
        with mock.patch.object(engine, "_set_clipboard_text", return_value=paste_engine.ClipboardWriteResult(True, 77)) as write, \
            mock.patch.object(engine, "_set_clipboard_image") as image_write:
            result = engine.paste(paths, content_type="file_paths", target_hwnd=456)
        self.assertTrue(result.started)
        write.assert_called_once_with(paths, mock.ANY, None)
        image_write.assert_not_called()

    def test_focus_and_press_succeeds_when_send_input_sends_all_events(self):
        fake_user32 = FakeUser32(send_count=paste_engine.EXPECTED_INPUT_COUNT)
        fake_kernel32 = FakeKernel32()
        engine = PasteEngine()

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine, "kernel32", fake_kernel32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = engine._focus_and_press(100)

        self.assertTrue(completion.success)
        self.assertEqual(paste_engine.EXPECTED_INPUT_COUNT, completion.send_input_count)
        self.assertTrue(completion.target_valid)
        self.assertTrue(completion.focus_attempted)
        self.assertTrue(completion.focus_succeeded)
        self.assertIsNone(completion.send_error)

    def test_focus_and_press_fails_when_send_input_is_incomplete(self):
        fake_user32 = FakeUser32(send_count=paste_engine.EXPECTED_INPUT_COUNT - 1)
        fake_kernel32 = FakeKernel32(error=87)
        engine = PasteEngine()

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine, "kernel32", fake_kernel32), \
            mock.patch.object(paste_engine.time, "sleep"), \
            self.assertLogs("app.paste_engine", level="WARNING") as logs:
            completion = engine._focus_and_press(100)

        self.assertFalse(completion.success)
        self.assertEqual(paste_engine.EXPECTED_INPUT_COUNT - 1, completion.send_input_count)
        self.assertEqual("send_input_incomplete", completion.reason)
        self.assertEqual(87, completion.send_error)
        self.assertIn("SendInput sent", "\n".join(logs.output))

    def test_focus_failure_does_not_send_input_to_another_window(self):
        fake_user32 = FakeUser32(
            send_count=paste_engine.EXPECTED_INPUT_COUNT,
            set_foreground=False,
        )
        fake_kernel32 = FakeKernel32(error=5)
        engine = PasteEngine()

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine, "kernel32", fake_kernel32), \
            mock.patch.object(paste_engine.time, "sleep"), \
            self.assertLogs("app.paste_engine", level="WARNING") as logs:
            completion = engine._focus_and_press(100)

        self.assertFalse(completion.success)
        self.assertTrue(completion.focus_attempted)
        self.assertFalse(completion.focus_succeeded)
        self.assertEqual("focus_denied", completion.reason)
        self.assertEqual(5, completion.focus_error)
        self.assertEqual(0, completion.send_input_count)
        self.assertEqual(0, fake_user32.send_calls)
        self.assertIn("SetForegroundWindow failed", "\n".join(logs.output))

    def test_invalid_target_does_not_send_input(self):
        for target in (None, 100):
            with self.subTest(target=target):
                fake_user32 = FakeUser32(send_count=4, is_window=False)
                with mock.patch.object(paste_engine, "user32", fake_user32), \
                    mock.patch.object(paste_engine.time, "sleep"):
                    completion = PasteEngine()._focus_and_press(target)
                self.assertFalse(completion.success)
                self.assertFalse(completion.target_valid)
                self.assertEqual(0, fake_user32.send_calls)

    def test_focus_change_during_paste_delay_does_not_send_input(self):
        fake_user32 = FakeUser32(send_count=4)

        def switch_window(_delay):
            fake_user32.foreground = 200

        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep", side_effect=switch_window):
            completion = PasteEngine()._focus_and_press(100)

        self.assertFalse(completion.success)
        self.assertEqual(0, completion.send_input_count)
        self.assertEqual(0, fake_user32.send_calls)

    def test_hwnd_reuse_race_revalidated_after_delay(self):
        # T1 (P1-1): window closed during the focus delay and the OS reused
        # the HWND value. Foreground still reports the stale handle, but the
        # revalidation must abort before SendInput.
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.IsWindow = mock.Mock(side_effect=[True, False])
        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = PasteEngine()._focus_and_press(100)

        self.assertFalse(completion.success)
        self.assertEqual(0, fake_user32.send_calls)
        self.assertEqual(0, completion.send_input_count)

    def test_modifiers_repressed_before_sendinput_aborts(self):
        # T2 (P2-1): modifiers released during the wait but re-pressed just
        # before injection. The final one-frame sample must abort.
        fake_user32 = FakeUser32(send_count=4)
        calls = []

        def gaks(key):
            calls.append(key)
            if len(calls) <= len(paste_engine.MODIFIER_KEYS):
                return 0
            return 0x8000 if key == 0x10 else 0

        fake_user32.GetAsyncKeyState = gaks
        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = PasteEngine()._focus_and_press(100)

        self.assertFalse(completion.success)
        self.assertEqual(0, fake_user32.send_calls)
        self.assertEqual("modifiers_held", completion.reason)

    def test_non_png_is_rejected_before_clipboard_open(self):
        with io.BytesIO() as buf, Image.new("RGB", (4, 4)) as image:
            image.save(buf, format="BMP")
            with mock.patch.object(paste_engine, "_open_clipboard_retry", return_value=False) as retry:
                result = PasteEngine().paste("", "image", image_data=buf.getvalue())
        self.assertFalse(result.clipboard_set)
        retry.assert_not_called()

    def test_decoder_fault_leaves_clipboard_alone_and_keeps_exception_text_private(self):
        with mock.patch.object(paste_engine, "load_stored_png", side_effect=RuntimeError("synthetic-private")), \
            mock.patch.object(paste_engine, "_open_clipboard_retry", return_value=False) as retry, \
            self.assertLogs("app.paste_engine", level="DEBUG") as logs:
            result = PasteEngine().paste("", "image", image_data=b"fixture")
        self.assertFalse(result.clipboard_set)
        retry.assert_not_called()
        self.assertNotIn("synthetic-private", "\n".join(logs.output))

    def test_png_over_pixel_limit_is_rejected_before_decode(self):
        with io.BytesIO() as buf, Image.new("RGB", (4, 4)) as image:
            image.save(buf, format="PNG")
            with mock.patch("app.config.MAX_IMAGE_PIXELS", 15), \
                mock.patch("PIL.PngImagePlugin.PngImageFile.load") as decode, \
                mock.patch.object(paste_engine, "_open_clipboard_retry", return_value=False) as retry:
                result = PasteEngine().paste("", "image", image_data=buf.getvalue())
        self.assertFalse(result.clipboard_set)
        decode.assert_not_called()
        retry.assert_not_called()

    def test_oversize_image_rejected_before_clipboard_open(self):
        # T3 (P2-5): oversized PNG input must be rejected before any
        # clipboard or decode work. Uses a synthetic padded PNG only.
        from app.config import MAX_IMAGE_BYTES

        image = Image.new("RGB", (4, 4), (1, 2, 3))
        with io.BytesIO() as buffer:
            image.save(buffer, format="PNG")
            small = buffer.getvalue()
        image.close()
        png_bytes = small + b"\x00" * (MAX_IMAGE_BYTES + 1 - len(small))
        self.assertEqual(MAX_IMAGE_BYTES + 1, len(png_bytes))
        with mock.patch.object(Image, "open") as decode, \
            mock.patch.object(paste_engine, "_open_clipboard_retry", return_value=False) as retry, \
            mock.patch.object(paste_engine.win32clipboard, "EmptyClipboard") as empty, \
            mock.patch.object(paste_engine.win32clipboard, "SetClipboardData"), \
            mock.patch.object(paste_engine.win32clipboard, "CloseClipboard"), \
            mock.patch.object(PasteEngine, "_capture_written_sequence", return_value=999):
            result = PasteEngine().paste("", "image", image_data=png_bytes)

        self.assertFalse(result.clipboard_set)
        decode.assert_not_called()
        retry.assert_not_called()
        empty.assert_not_called()

    def test_text_write_exception_closes_once_and_skips_worker(self):
        # T4: clipboard write failure must release the clipboard exactly
        # once and never start the paste worker. Synthetic failure only.
        threads = SyncThreadFactory()
        monitor = FakeMonitor()
        engine = PasteEngine(thread_factory=threads)
        with mock.patch.object(paste_engine, "_open_clipboard_retry", return_value=True), \
            mock.patch.object(paste_engine.win32clipboard, "EmptyClipboard"), \
            mock.patch.object(
                paste_engine.win32clipboard,
                "SetClipboardText",
                side_effect=RuntimeError("synthetic failure"),
            ), \
            mock.patch.object(paste_engine.win32clipboard, "CloseClipboard") as close:
            result = engine.paste("synthetic fixture", monitor=monitor)

        self.assertFalse(result.clipboard_set)
        self.assertFalse(result.started)
        close.assert_called_once()
        self.assertEqual([], threads.created)

    def test_partial_sendinput_reports_send_error(self):
        # T5 (P2-2): partial SendInput (3/4) must fail with send_error kept.
        fake_user32 = FakeUser32(send_count=3)
        fake_kernel32 = FakeKernel32(error=5)
        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine, "kernel32", fake_kernel32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = PasteEngine()._focus_and_press(100)

        self.assertFalse(completion.success)
        self.assertEqual(3, completion.send_input_count)
        self.assertEqual(5, completion.send_error)
        self.assertEqual("send_input_incomplete", completion.reason)

    def test_completion_callback_exception_is_logged(self):
        threads = SyncThreadFactory()
        engine = StubPasteEngine(thread_factory=threads)

        def fail_callback(completion):
            raise RuntimeError("boom")

        with self.assertLogs("app.paste_engine", level="ERROR") as logs:
            engine.paste("hello", on_complete=fail_callback)

        self.assertIn("Paste completion callback failed", "\n".join(logs.output))

    def test_final_gate_aborts_on_late_focus_change(self):
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.GetForegroundWindow = mock.Mock(side_effect=[100, 200])
        fake_user32.GetClipboardSequenceNumber = mock.Mock(return_value=77)
        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = PasteEngine()._focus_and_press(100, expected_sequence=77)

        self.assertFalse(completion.success)
        self.assertEqual(0, completion.send_input_count)
        self.assertEqual(0, fake_user32.send_calls)
        self.assertEqual("focus_changed", completion.reason)

    def test_final_gate_aborts_on_late_clipboard_change(self):
        fake_user32 = FakeUser32(send_count=4)
        fake_user32.GetClipboardSequenceNumber = mock.Mock(side_effect=[77, 77, 78])
        with mock.patch.object(paste_engine, "user32", fake_user32), \
            mock.patch.object(paste_engine.time, "sleep"):
            completion = PasteEngine()._focus_and_press(100, expected_sequence=77)

        self.assertFalse(completion.success)
        self.assertEqual(0, completion.send_input_count)
        self.assertEqual(0, fake_user32.send_calls)
        self.assertEqual("clipboard_changed", completion.reason)

    def test_image_without_data_aborts_without_wiping_clipboard(self):
        monitor = FakeMonitor()
        engine = PasteEngine()
        with mock.patch.object(paste_engine.win32clipboard, "EmptyClipboard") as empty:
            result = engine.paste("", content_type="image", image_data=None, monitor=monitor)

        self.assertFalse(result.clipboard_set)
        self.assertEqual("clipboard_write_failed", result.reason)
        empty.assert_not_called()
        self.assertEqual(0, monitor.set_calls)
        self.assertEqual(0, monitor.clear_calls)

    def test_verified_write_registers_own_sequence(self):
        threads = SyncThreadFactory()
        monitor = FakeMonitor()
        engine = PasteEngine(thread_factory=threads)
        with mock.patch.object(paste_engine, "win32clipboard") as cb, \
            mock.patch.object(engine, "_capture_written_sequence", return_value=(77, False)), \
            mock.patch.object(PasteEngine, "_focus_and_press", return_value=make_completion()):
            cb.CF_UNICODETEXT = 13
            result = engine.paste("hello", monitor=monitor)

        self.assertTrue(result.started)
        self.assertEqual([77], monitor.own_sequences)


if __name__ == "__main__":
    unittest.main()
