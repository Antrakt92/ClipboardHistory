import io
import queue
import sqlite3
import threading
import unittest
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

from app.paste_engine import PasteCompletion, PasteEngine, PasteStartResult
from app.popup_window import (
    CLEAR_UNPINNED_ACTION,
    CLEAR_UNPINNED_LABEL,
    DANGER,
    DELETE_ALL_ACTION,
    DELETE_ALL_LABEL,
    HISTORY_PAGE_SIZE,
    PREVIEW_GAP,
    PREVIEW_MARGIN,
    TEXT_SECONDARY,
    PopupWindow,
    _calculate_preview_position,
    _clamp_history_limit,
    _format_history_count,
    _format_text_metadata,
    _format_text_preview,
    _should_show_load_more,
)
from app.runtime_status import RuntimeIssue


class PopupPreviewPositionTests(unittest.TestCase):
    def test_preview_prefers_right_side_when_it_fits(self):
        x, y = _calculate_preview_position(
            popup_x=100,
            popup_width=300,
            anchor_y=200,
            preview_width=200,
            preview_height=150,
            work_area=(0, 0, 1000, 800),
        )

        self.assertEqual(100 + 300 + PREVIEW_GAP, x)
        self.assertEqual(200, y)

    def test_preview_uses_left_side_when_right_side_does_not_fit(self):
        x, y = _calculate_preview_position(
            popup_x=700,
            popup_width=250,
            anchor_y=200,
            preview_width=200,
            preview_height=150,
            work_area=(0, 0, 1000, 800),
        )

        self.assertEqual(700 - 200 - PREVIEW_GAP, x)
        self.assertEqual(200, y)

    def test_preview_clamps_inside_narrow_work_area(self):
        x, y = _calculate_preview_position(
            popup_x=100,
            popup_width=260,
            anchor_y=200,
            preview_width=200,
            preview_height=150,
            work_area=(0, 0, 420, 500),
        )

        self.assertGreaterEqual(x, PREVIEW_MARGIN)
        self.assertLessEqual(x + 200, 420 - PREVIEW_MARGIN)
        self.assertEqual(200, y)

    def test_preview_clamps_with_negative_monitor_coordinates(self):
        x, y = _calculate_preview_position(
            popup_x=-500,
            popup_width=360,
            anchor_y=1000,
            preview_width=250,
            preview_height=200,
            work_area=(-1920, 40, -100, 1040),
        )

        self.assertGreaterEqual(x, -1920 + PREVIEW_MARGIN)
        self.assertLessEqual(x + 250, -100 - PREVIEW_MARGIN)
        self.assertEqual(1040 - 200 - PREVIEW_MARGIN, y)

    def test_preview_wider_or_taller_than_work_area_uses_safe_anchor(self):
        x, y = _calculate_preview_position(
            popup_x=120,
            popup_width=100,
            anchor_y=130,
            preview_width=500,
            preview_height=200,
            work_area=(100, 100, 300, 250),
        )

        self.assertEqual(100, x)
        self.assertEqual(100, y)

    def test_preview_clamps_vertical_edges(self):
        _, top_y = _calculate_preview_position(
            popup_x=100,
            popup_width=200,
            anchor_y=-50,
            preview_width=120,
            preview_height=100,
            work_area=(0, 0, 800, 600),
        )
        _, bottom_y = _calculate_preview_position(
            popup_x=100,
            popup_width=200,
            anchor_y=580,
            preview_width=120,
            preview_height=100,
            work_area=(0, 0, 800, 600),
        )

        self.assertEqual(PREVIEW_MARGIN, top_y)
        self.assertEqual(600 - 100 - PREVIEW_MARGIN, bottom_y)


class PopupHistoryFooterTests(unittest.TestCase):
    def test_file_path_preview_explicitly_says_it_is_text(self):
        entry = {"content_type": "file_paths", "preview": r"C:\Synthetic\report.txt"}
        self.assertEqual(
            "FILE PATHS (text)  ·  C:\\Synthetic\\report.txt",
            _format_text_preview(entry),
        )
        self.assertEqual("ordinary", _format_text_preview({
            "content_type": "text", "preview": "ordinary",
        }))

    def test_truncated_text_label_states_exact_saved_prefix(self):
        self.assertEqual("First 50,000 of 60,123 chars", _format_text_metadata({
            "content_len": 60123, "truncated": True,
        }))
        self.assertEqual("50,000 chars", _format_text_metadata({"content_len": 50000}))
        self.assertEqual("", _format_text_metadata({"content_len": 20}))

    def test_history_count_label_formats_loaded_and_total(self):
        self.assertEqual("0 items", _format_history_count(0, 0))
        self.assertEqual("1 item", _format_history_count(1, 1))
        self.assertEqual("30/87 items", _format_history_count(30, 87))
        self.assertEqual("87 items", _format_history_count(87, 87))
        self.assertEqual("87 items", _format_history_count(120, 87))

    def test_load_more_visibility_depends_on_loaded_total(self):
        self.assertFalse(_should_show_load_more(0, 0))
        self.assertFalse(_should_show_load_more(30, 30))
        self.assertTrue(_should_show_load_more(30, 31))
        self.assertTrue(_should_show_load_more(60, 87))
        self.assertFalse(_should_show_load_more(87, 87))

    def test_history_limit_clamps_after_mutations(self):
        self.assertEqual(HISTORY_PAGE_SIZE, _clamp_history_limit(1, 0))
        self.assertEqual(HISTORY_PAGE_SIZE, _clamp_history_limit(1, 20))
        self.assertEqual(60, _clamp_history_limit(60, 87))
        self.assertEqual(87, _clamp_history_limit(120, 87))


def make_completion(success=True):
    sent = 4 if success else 3
    return PasteCompletion(
        target_hwnd=100,
        target_valid=True,
        focus_attempted=True,
        focus_succeeded=True,
        focus_error=None,
        send_input_count=sent,
        expected_input_count=4,
        send_error=None if success else 5,
        success=success,
    )


class FakePopupDatabase:
    def __init__(self):
        self.touched = []
        self.entries = {
            1: {
                "id": 1,
                "content": "hello",
                "content_type": "text",
                "image_data": None,
            }
        }

    def get_entry(self, entry_id):
        return self.entries.get(entry_id)

    def touch_entry(self, entry_id):
        self.touched.append(entry_id)


class FakePasteEngine:
    def __init__(self, start_result=None):
        self.start_result = start_result or PasteStartResult(
            clipboard_set=True,
            started=True,
            content_type="text",
        )
        self.calls = []
        self.on_complete = None
        self.begin_request = mock.Mock(return_value=object())
        self.request = None

    def paste(
        self,
        content,
        content_type="text",
        target_hwnd=None,
        monitor=None,
        image_data=None,
        on_complete=None,
        request=None,
    ):
        self.request = request
        self.calls.append((content, content_type, target_hwnd, monitor, image_data))
        self.on_complete = on_complete
        return self.start_result


class FakePopup:
    def __init__(self, paste_engine):
        self._visible = True
        self.db = FakePopupDatabase()
        self.paste_engine = paste_engine
        self._prev_hwnd = 1234
        self.monitor = object()
        self.closed = False
        self.after_calls = []
        self.after_should_fail = False
        self.notices = []
        self.on_notice = self.notices.append

    def close(self):
        self.closed = True
        self._visible = False

    def _ensure_current_search(self):
        return True

    def after(self, delay, callback):
        if self.after_should_fail:
            raise RuntimeError("after failed")
        self.after_calls.append(delay)
        callback()

    def _schedule_paste_completion(self, entry_id, completion):
        return PopupWindow._schedule_paste_completion(self, entry_id, completion)

    def _handle_paste_completion(self, entry_id, completion):
        return PopupWindow._handle_paste_completion(self, entry_id, completion)

    def _start_paste(self, *args):
        return PopupWindow._start_paste(self, *args)

    def _schedule_paste_notice(self, clipboard_set, reason=None):
        return PopupWindow._schedule_paste_notice(self, clipboard_set, reason)

    def _notify_paste_result(self, clipboard_set, reason=None):
        return PopupWindow._notify_paste_result(self, clipboard_set, reason)


class FakeStatusLabel:
    def __init__(self):
        self.text = None
        self.text_color = None
        self.packed = False
        self.pack_calls = []
        self.forget_calls = 0

    def configure(self, **kwargs):
        if "text" in kwargs:
            self.text = kwargs["text"]
        if "text_color" in kwargs:
            self.text_color = kwargs["text_color"]

    def pack(self, **kwargs):
        self.packed = True
        self.pack_calls.append(kwargs)

    def pack_forget(self):
        self.packed = False
        self.forget_calls += 1


class FakeStatusPopup:
    def __init__(self):
        self._status_label = FakeStatusLabel()
        self._status_label_visible = False


class PopupStatusTests(unittest.TestCase):
    def test_status_snapshot_hides_and_shows_header_status(self):
        popup = FakeStatusPopup()

        PopupWindow.set_status_snapshot(popup, ())
        self.assertEqual("", popup._status_label.text)
        self.assertFalse(popup._status_label.packed)

        PopupWindow.set_status_snapshot(
            popup,
            (RuntimeIssue("hotkey", "Hotkey unavailable"),),
        )
        self.assertEqual("Status: Hotkey unavailable", popup._status_label.text)
        self.assertEqual(DANGER, popup._status_label.text_color)
        self.assertTrue(popup._status_label.packed)
        self.assertTrue(popup._status_label_visible)

        PopupWindow.set_status_snapshot(
            popup,
            (
                RuntimeIssue("hotkey", "Hotkey unavailable"),
                RuntimeIssue("clipboard_listener", "Clipboard listener unavailable"),
            ),
        )
        self.assertEqual("Status: 2 issues", popup._status_label.text)
        self.assertEqual(1, len(popup._status_label.pack_calls))

        PopupWindow.set_status_snapshot(popup, ())
        self.assertEqual("", popup._status_label.text)
        self.assertFalse(popup._status_label.packed)
        self.assertFalse(popup._status_label_visible)

    def test_status_snapshot_shows_pause_without_issue_prefix(self):
        popup = FakeStatusPopup()

        PopupWindow.set_status_snapshot(popup, (), recording_paused=True)

        self.assertEqual("Recording paused", popup._status_label.text)
        self.assertTrue(popup._status_label.packed)


class FakeClearButton:
    def __init__(self, text):
        self.text = text
        self.text_color = TEXT_SECONDARY

    def configure(self, **kwargs):
        if "text" in kwargs:
            self.text = kwargs["text"]
        if "text_color" in kwargs:
            self.text_color = kwargs["text_color"]


class FakeClearDatabase:
    def __init__(self):
        self.clear_unpinned_calls = 0
        self.clear_all_calls = 0

    def clear_unpinned(self):
        self.clear_unpinned_calls += 1
        return 2

    def clear_all(self):
        self.clear_all_calls += 1
        return 3


class FakeClearPopup:
    def __init__(self):
        self._visible = True
        self._pending_clear_action = None
        self._clear_reset_after_id = None
        self._clear_pending = False
        self.on_notice = mock.Mock()
        self._clear_results = queue.Queue()
        self._clear_unpinned_btn = FakeClearButton(CLEAR_UNPINNED_LABEL)
        self._delete_all_btn = FakeClearButton(DELETE_ALL_LABEL)
        self.db = FakeClearDatabase()
        self.after_callbacks = {}
        self.after_cancelled = []
        self.load_calls = []
        self._current_search_query = None
        self.search_entry = mock.Mock()
        self.search_entry.get.return_value = ""
        self._search_after_id = None
        self._work_thread_factory = ImmediateClearThread
        self.event_generate = mock.Mock()

    def after(self, delay, callback):
        after_id = f"after-{len(self.after_callbacks) + 1}"
        self.after_callbacks[after_id] = (delay, callback)
        return after_id

    def after_cancel(self, after_id):
        self.after_cancelled.append(after_id)

    def _request_search(self, query, reset=False):
        self.load_calls.append((query, reset))

    def _cancel_clear_reset_timer(self):
        return PopupWindow._cancel_clear_reset_timer(self)

    def _configure_clear_buttons(self):
        return PopupWindow._configure_clear_buttons(self)

    def _run_clear_action(self, action):
        return PopupWindow._run_clear_action(self, action)

    def _reset_clear_confirm(self, force=False):
        return PopupWindow._reset_clear_confirm(self, force=force)

    def _set_clear_buttons_busy(self, action):
        return PopupWindow._set_clear_buttons_busy(self, action)

    def _run_clear_worker(self, action):
        return PopupWindow._run_clear_worker(self, action)

    def _on_clear_done(self):
        return PopupWindow._on_clear_done(self)


class ImmediateClearThread:
    """Synchronous stand-in for the clear worker factory."""

    def __init__(self, target, args=(), daemon=None):
        self._target = target
        self._args = args
        self.daemon = daemon

    def start(self):
        self._target(*self._args)


class DeferredClearThread:
    """Records the clear worker without running it (pending stays True)."""

    instances: ClassVar[list] = []

    def __init__(self, target, args=(), daemon=None):
        self._target = target
        self._args = args
        self.daemon = daemon
        DeferredClearThread.instances.append(self)

    def start(self):
        pass


class PopupClearActionTests(unittest.TestCase):
    def test_expired_confirmation_cannot_delete_when_timer_dispatch_is_late(self):
        popup = FakeClearPopup()
        with mock.patch("app.popup_window.time.monotonic", side_effect=[100, 103]):
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        self.assertEqual(0, popup.db.clear_all_calls)
        self.assertEqual("Delete all?", popup._delete_all_btn.text)

    def test_failed_timer_never_leaves_delete_armed(self):
        popup = FakeClearPopup()
        popup.after = mock.Mock(side_effect=RuntimeError)
        for _ in range(2):
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        self.assertEqual(0, popup.db.clear_all_calls)
        self.assertIsNone(popup._pending_clear_action)

    def test_clear_error_is_visible_and_worker_does_not_signal_tk(self):
        popup = FakeClearPopup()
        popup.db.clear_all = mock.Mock(side_effect=RuntimeError)
        with self.assertLogs("app.popup_window", level="ERROR"):
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        popup.event_generate.assert_not_called()
        popup.on_notice.assert_called_once_with("Could not clear clipboard history")
        self.assertFalse(popup._clear_pending)

    def test_clear_completion_refreshes_the_new_query_or_skips_hidden_popup(self):
        for visible in (True, False):
            with self.subTest(visible=visible):
                DeferredClearThread.instances.clear()
                popup = FakeClearPopup()
                popup._work_thread_factory = DeferredClearThread
                popup._current_search_query = "old"
                PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)
                PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)
                popup._visible = visible
                popup.search_entry.get.return_value = " new "
                if visible:
                    popup._search_after_id = "debounced-search"
                worker = DeferredClearThread.instances[0]
                worker._target(*worker._args)
                self.assertTrue(popup._clear_pending)
                _, poll = list(popup.after_callbacks.values())[-1]
                poll()
                self.assertFalse(popup._clear_pending)
                self.assertEqual([("new", True)] if visible else [], popup.load_calls)
                if visible:
                    self.assertIn("debounced-search", popup.after_cancelled)
                else:
                    popup.search_entry.get.assert_not_called()

    def test_inline_clear_fallback_reloads_only_once(self):
        popup = FakeClearPopup()
        popup._work_thread_factory = mock.Mock(side_effect=RuntimeError("no worker"))
        with self.assertLogs("app.popup_window", level="ERROR"):
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
            PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        self.assertEqual(1, popup.db.clear_all_calls)
        self.assertEqual([(None, False)], popup.load_calls)

    def test_clear_confirmation_tracks_only_one_pending_action(self):
        popup = FakeClearPopup()

        PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)
        first_timer = popup._clear_reset_after_id
        self.assertEqual(CLEAR_UNPINNED_ACTION, popup._pending_clear_action)
        self.assertEqual("Clear?", popup._clear_unpinned_btn.text)
        self.assertEqual(DANGER, popup._clear_unpinned_btn.text_color)
        self.assertEqual(DELETE_ALL_LABEL, popup._delete_all_btn.text)

        PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        self.assertEqual([first_timer], popup.after_cancelled)
        self.assertEqual(DELETE_ALL_ACTION, popup._pending_clear_action)
        self.assertEqual(CLEAR_UNPINNED_LABEL, popup._clear_unpinned_btn.text)
        self.assertEqual("Delete all?", popup._delete_all_btn.text)
        self.assertEqual(DANGER, popup._delete_all_btn.text_color)

    def test_clear_unpinned_confirmation_calls_clear_unpinned_and_reloads(self):
        popup = FakeClearPopup()

        PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)
        PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)

        self.assertEqual(1, popup.db.clear_unpinned_calls)
        self.assertEqual(0, popup.db.clear_all_calls)
        self.assertEqual([(None, False)], popup.load_calls)
        self.assertIsNone(popup._pending_clear_action)
        self.assertEqual(CLEAR_UNPINNED_LABEL, popup._clear_unpinned_btn.text)

    def test_delete_all_confirmation_calls_clear_all_and_reloads(self):
        popup = FakeClearPopup()

        PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)

        self.assertEqual(0, popup.db.clear_unpinned_calls)
        self.assertEqual(1, popup.db.clear_all_calls)
        self.assertEqual([(None, False)], popup.load_calls)
        self.assertIsNone(popup._pending_clear_action)
        self.assertEqual(DELETE_ALL_LABEL, popup._delete_all_btn.text)

    def test_clear_reset_restores_both_buttons(self):
        popup = FakeClearPopup()

        PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)
        PopupWindow._reset_clear_confirm(popup, force=True)

        self.assertIsNone(popup._pending_clear_action)
        self.assertEqual(CLEAR_UNPINNED_LABEL, popup._clear_unpinned_btn.text)
        self.assertEqual(TEXT_SECONDARY, popup._clear_unpinned_btn.text_color)
        self.assertEqual(DELETE_ALL_LABEL, popup._delete_all_btn.text)
        self.assertEqual(TEXT_SECONDARY, popup._delete_all_btn.text_color)

    def test_second_confirm_while_clear_pending_is_ignored(self):
        DeferredClearThread.instances.clear()
        popup = FakeClearPopup()
        popup._work_thread_factory = DeferredClearThread

        PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)
        PopupWindow._confirm_clear_action(popup, CLEAR_UNPINNED_ACTION)
        PopupWindow._confirm_clear_action(popup, DELETE_ALL_ACTION)

        self.assertEqual(1, len(DeferredClearThread.instances))
        self.assertEqual(0, popup.db.clear_unpinned_calls)
        self.assertEqual("Clearing…", popup._clear_unpinned_btn.text)
        self.assertEqual([], popup.load_calls)


class PopupPasteActionTests(unittest.TestCase):
    def test_external_copy_during_entry_lookup_cancels_paste_before_write(self):
        popup = FakePopup(PasteEngine())
        with mock.patch("app.paste_engine.user32") as user, \
            mock.patch("app.paste_engine.kernel32"), \
            mock.patch("app.paste_engine.win32clipboard") as clipboard:
            user.GetClipboardSequenceNumber.return_value = 10

            def slow_lookup(entry_id):
                user.GetClipboardSequenceNumber.return_value = 11
                return popup.db.entries[entry_id]

            popup.db.get_entry = slow_lookup
            popup.monitor = mock.Mock()
            with self.assertLogs("app.popup_window", level="WARNING"):
                PopupWindow._on_item_click(popup, 1)
            clipboard.OpenClipboard.assert_not_called()
        self.assertEqual(["Clipboard changed during paste; automatic paste cancelled"], popup.notices)

    def test_new_selection_supersedes_image_waiting_for_worker(self):
        engine = PasteEngine()
        popup = FakePopup(engine)
        popup.db.entries[1].update(content_type="image", image_data=b"synthetic")
        popup._paste_thread_factory = mock.Mock()
        with mock.patch("app.paste_engine.user32") as user, \
            mock.patch.object(engine, "_set_clipboard_image") as write:
            user.GetClipboardSequenceNumber.return_value = 12
            PopupWindow._on_item_click(popup, 1)
            job = popup._paste_thread_factory.call_args.kwargs
            engine.begin_request()
            job["target"](*job["args"])
        write.assert_not_called()
        self.assertEqual([], popup.notices)

    def test_superseded_request_has_no_notice_or_touch(self):
        engine = FakePasteEngine(PasteStartResult(False, False, "text", "superseded"))
        popup = FakePopup(engine)
        PopupWindow._on_item_click(popup, 1)
        engine.begin_request.assert_called_once_with()
        self.assertIs(engine.begin_request.return_value, engine.request)
        engine.on_complete(SimpleNamespace(success=False, reason="superseded"))
        self.assertEqual([], popup.notices)
        self.assertEqual([], popup.db.touched)

    def test_image_worker_start_failure_reports_failure(self):
        popup = FakePopup(FakePasteEngine())
        popup.db.entries[1].update(content_type="image", image_data=b"synthetic")
        popup._paste_thread_factory = mock.Mock(side_effect=RuntimeError)
        PopupWindow._on_item_click(popup, 1)
        self.assertEqual(["Could not copy to clipboard"], popup.notices)
        self.assertEqual([], popup.paste_engine.calls)

    def test_item_click_does_not_touch_entry_immediately(self):
        paste_engine = FakePasteEngine()
        popup = FakePopup(paste_engine)

        PopupWindow._on_item_click(popup, 1)

        self.assertEqual([], popup.db.touched)
        self.assertTrue(popup.closed)
        self.assertEqual(1, len(paste_engine.calls))

    def test_failed_start_result_does_not_touch_entry(self):
        paste_engine = FakePasteEngine(
            PasteStartResult(
                clipboard_set=False,
                started=False,
                content_type="text",
                reason="clipboard_write_failed",
            )
        )
        popup = FakePopup(paste_engine)

        with self.assertLogs("app.popup_window", level="WARNING"):
            PopupWindow._on_item_click(popup, 1)

        self.assertEqual([], popup.db.touched)
        self.assertIsNotNone(paste_engine.on_complete)
        self.assertEqual(["Could not copy to clipboard"], popup.notices)

    def test_successful_completion_touches_entry_through_after(self):
        paste_engine = FakePasteEngine()
        popup = FakePopup(paste_engine)
        PopupWindow._on_item_click(popup, 1)

        paste_engine.on_complete(make_completion(success=True))

        self.assertEqual([0], popup.after_calls)
        self.assertEqual([1], popup.db.touched)

    def test_failed_completion_does_not_touch_entry(self):
        paste_engine = FakePasteEngine()
        popup = FakePopup(paste_engine)
        PopupWindow._on_item_click(popup, 1)

        with self.assertLogs("app.popup_window", level="WARNING"):
            paste_engine.on_complete(make_completion(success=False))

        self.assertEqual([], popup.db.touched)
        self.assertEqual(["Copied to clipboard; automatic paste cancelled"], popup.notices)

    def test_cancel_notice_names_clipboard_change(self):
        popup = FakePopup(FakePasteEngine())
        popup._notify_paste_result(True, "clipboard_changed")
        popup._notify_paste_result(True, "clipboard_verification_failed")
        popup._notify_paste_result(True, "modifiers_held")
        popup._notify_paste_result(False, "clipboard_changed")
        popup._notify_paste_result(False, "clipboard_verification_failed")
        self.assertEqual(
            ["Clipboard changed during paste; automatic paste cancelled",
             "Automatic paste cancelled because the clipboard could not be verified",
             "Copied to clipboard; automatic paste cancelled",
             "Clipboard changed during paste; automatic paste cancelled",
             "Automatic paste cancelled because the clipboard could not be verified"],
            popup.notices,
        )

    def test_image_conversion_starts_only_on_worker(self):
        paste_engine = FakePasteEngine()
        popup = FakePopup(paste_engine)
        popup.db.entries[2] = {
            "id": 2, "content": "", "content_type": "image", "image_data": b"synthetic",
        }
        workers = []

        class DeferredThread:
            def __init__(self, target, args, daemon):
                self.target = target
                self.args = args
                self.daemon = daemon

            def start(self):
                workers.append(self)

        popup._paste_thread_factory = DeferredThread
        PopupWindow._on_item_click(popup, 2)
        self.assertTrue(popup.closed)
        self.assertEqual([], paste_engine.calls)
        paste_engine.begin_request.assert_called_once_with()
        self.assertTrue(workers[0].daemon)
        workers[0].target(*workers[0].args)
        self.assertIs(paste_engine.request, paste_engine.begin_request.return_value)
        self.assertEqual("image", paste_engine.calls[0][1])

    def test_after_failure_is_logged_and_does_not_touch_entry(self):
        paste_engine = FakePasteEngine()
        popup = FakePopup(paste_engine)
        popup.after_should_fail = True
        PopupWindow._on_item_click(popup, 1)

        with self.assertLogs("app.popup_window", level="ERROR") as logs:
            paste_engine.on_complete(make_completion(success=True))

        self.assertEqual([], popup.db.touched)
        self.assertIn("Failed to schedule paste completion", "\n".join(logs.output))


class PopupSearchSafetyTests(unittest.TestCase):
    def make_async_popup(self):
        popup = object.__new__(PopupWindow)
        popup._clear_pending = False
        popup._thumb_cache = {}
        popup._visible = True
        popup._search_generation = 0
        popup._search_pending = False
        popup._search_requested_query = None
        popup._current_search_query = None
        popup._search_job = None
        popup._search_worker_running = False
        popup._search_lock = threading.Lock()
        popup._search_results = queue.Queue()
        popup._search_poll_after_id = None
        popup._loaded_limit = HISTORY_PAGE_SIZE
        popup.db = mock.Mock()
        popup.db.search_history_page.side_effect = lambda limit, search_query: ([{"id": search_query}], 1)
        popup.after = mock.Mock(return_value="poll")
        popup._load_items = mock.Mock()
        workers = []

        class DeferredThread:
            def __init__(self, target, daemon):
                self.target = target
                self.daemon = daemon

            def start(self):
                workers.append(self)

        popup._search_thread_factory = DeferredThread
        return popup, workers

    def test_search_runs_off_ui_thread_and_discards_superseded_result(self):
        popup, workers = self.make_async_popup()
        popup._request_search("старый", reset=True)
        popup._request_search("новый", reset=True)
        popup.db.search_history_page.assert_not_called()
        self.assertEqual(1, len(workers))
        workers[0].target()
        popup._poll_search_results()
        popup.db.search_history_page.assert_called_once_with(limit=HISTORY_PAGE_SIZE, search_query="новый")
        popup._load_items.assert_called_once_with(
            "новый", reset=True, preserve_scroll=False, page=([{"id": "новый"}], 1), thumbs={},
        )
        self.assertFalse(popup._search_pending)

    def test_superseded_page_stops_decoding_and_reused_thumbnails_skip_reads(self):
        popup, workers = self.make_async_popup()
        popup._thumb_cache = {1: object()}
        page = ([{"id": i, "content_type": "image"} for i in range(1, 4)], 3)
        popup.db.search_history_page.side_effect = [page, ([], 0)]
        image = mock.Mock()

        def decode(_db, entry_id, _size):
            popup._request_search("next", reset=True)
            return image

        with mock.patch("app.popup_window._read_popup_image", side_effect=decode) as read:
            popup._request_search(None, reset=True)
            workers[0].target()
            popup._poll_search_results()
        self.assertEqual([2], [call.args[1] for call in read.call_args_list])
        image.close.assert_called_once_with()

    def test_load_more_during_debounce_refreshes_changed_query(self):
        popup = self.make_popup(query="new", loaded_query="old")
        popup._loaded_limit = HISTORY_PAGE_SIZE
        popup._total_items = 80
        popup._load_more_items()
        popup._request_search.assert_called_once_with("new", reset=True)
        self.assertEqual(HISTORY_PAGE_SIZE, popup._loaded_limit)

    def test_edit_invalidates_old_page_before_debounce_fires(self):
        popup, workers = self.make_async_popup()
        popup._last_search_text = "old"
        popup._search_after_id = None
        popup.search_entry = mock.Mock()
        popup.search_entry.get.return_value = "new"
        popup._request_search("old", reset=True)
        workers[0].target()
        popup._on_search_change()
        popup._poll_search_results()
        popup._load_items.assert_not_called()
        popup.after_cancel = mock.Mock()
        popup._do_search()
        workers[1].target()
        popup._poll_search_results()
        self.assertEqual("new", popup._load_items.call_args.args[0])

    def test_inflight_search_cannot_replace_newer_query(self):
        popup, workers = self.make_async_popup()

        def fetch(limit, search_query):
            if search_query == "old":
                popup._request_search("new", reset=True)
            return ([{"id": search_query}], 1)

        popup.db.search_history_page.side_effect = fetch
        popup._request_search("old", reset=True)
        workers[0].target()
        popup._poll_search_results()
        self.assertEqual(["old", "new"], [call.kwargs["search_query"] for call in popup.db.search_history_page.call_args_list])
        popup._load_items.assert_called_once_with(
            "new", reset=True, preserve_scroll=False, page=([{"id": "new"}], 1), thumbs={},
        )

    def test_closed_generation_never_renders_after_reopen(self):
        popup, workers = self.make_async_popup()
        popup._request_search("before", reset=True)
        popup._visible = False
        popup._search_generation += 1
        popup._search_pending = False
        workers[0].target()
        popup._visible = True
        popup._poll_search_results()
        popup._load_items.assert_not_called()

    def test_pending_search_rejects_action_on_old_row(self):
        popup, _workers = self.make_async_popup()
        popup.search_entry = mock.Mock()
        popup.search_entry.get.return_value = "new"
        popup._search_requested_query = "new"
        popup._search_pending = True
        popup._current_search_query = "old"
        self.assertFalse(popup._ensure_current_search())

    def test_worker_start_failure_clears_pending_and_old_selection(self):
        popup, _workers = self.make_async_popup()
        popup._search_thread_factory = mock.Mock(side_effect=RuntimeError("thread unavailable"))
        with self.assertLogs("app.popup_window", level="ERROR"):
            popup._request_search("new", reset=True)
        self.assertFalse(popup._search_pending)
        self.assertFalse(popup._search_worker_running)
        self.assertIsNone(popup._search_job)
        popup._load_items.assert_called_once_with(
            "new", reset=True, page=([], 0), search_error=True,
        )

    def test_empty_search_results_are_distinct_from_empty_history_and_use_one_page_query(self):
        for query, message in (
            ("missing", "No matches\nTry a different search"),
            (None, "Nothing here yet\nCopy something to get started"),
        ):
            with self.subTest(query=query):
                popup, workers = self.make_async_popup()
                popup._current_search_query = query
                popup._loaded_limit = 60
                popup._items_inner = mock.Mock()
                popup._items_inner.winfo_children.return_value = []
                popup._update_history_footer = mock.Mock()
                popup._hide_image_preview = mock.Mock()
                del popup._load_items
                popup.db.search_history_page.side_effect = [([], 0)]
                popup._request_search(query)
                workers[0].target()
                with mock.patch("app.popup_window.tk.Label") as label:
                    popup._poll_search_results()
                self.assertEqual(message, label.call_args.kwargs["text"])
                popup.db.search_history_page.assert_called_once_with(limit=60, search_query=query)
                popup.db.get_history_page.assert_not_called()
                popup.db.get_history_count.assert_not_called()
                popup.db.get_history.assert_not_called()
                self.assertEqual(HISTORY_PAGE_SIZE, popup._loaded_limit)

    def test_failed_thumbnail_does_not_block_page_or_next_search(self):
        popup, workers = self.make_async_popup()
        popup.db.search_history_page.side_effect = [
            ([{"id": 1, "content_type": "image"}], 1),
            ([{"id": 2, "content_type": "text"}], 1),
        ]
        popup.db.get_image_data.return_value = b"fixture"
        with mock.patch("app.popup_window.load_stored_png", side_effect=MemoryError):
            for query in ("first", "next"):
                popup._request_search(query, reset=True)
                workers[-1].target()
                popup._poll_search_results()
                self.assertFalse(popup._search_worker_running)
                self.assertFalse(popup._search_pending)
                self.assertEqual({}, popup._load_items.call_args.kwargs["thumbs"])
        self.assertEqual(2, popup._load_items.call_count)
        self.assertEqual(2, len(workers))

    def test_search_worker_decodes_page_thumbnails_off_ui_thread(self):
        from PIL import Image as TestPILImage
        buf = io.BytesIO()
        TestPILImage.new("RGB", (600, 300), (0, 0, 255)).save(buf, format="PNG")
        popup, workers = self.make_async_popup()
        entries = [{"id": 1, "content_type": "image"}, {"id": 2, "content_type": "text"}]
        popup.db.search_history_page.side_effect = lambda limit, search_query: (entries, 2)
        popup.db.get_image_data = mock.Mock(return_value=buf.getvalue())
        popup._request_search(None, reset=True)
        workers[0].target()
        popup._poll_search_results()
        thumbs = popup._load_items.call_args.kwargs["thumbs"]
        self.assertEqual({1}, set(thumbs))
        self.addCleanup(thumbs[1].close)
        self.assertEqual((64, 32), thumbs[1].size)
        popup.db.get_image_data.assert_called_once_with(1)

    def make_popup(self, query="", loaded_query=None):
        popup = object.__new__(PopupWindow)
        popup._clear_pending = False
        popup._visible = True
        popup._current_search_query = loaded_query
        popup._search_requested_query = loaded_query
        popup._search_pending = False
        popup._search_after_id = "pending-search"
        popup.search_entry = mock.Mock()
        popup.search_entry.get.return_value = query
        popup._selected_index = 0
        popup._item_data = [{"id": 1}]
        popup.after_cancel = mock.Mock()
        popup._on_item_click = mock.Mock()
        popup._delete_item = mock.Mock()
        popup._toggle_pin = mock.Mock()

        def load(*args, **kwargs):
            popup._selected_index = -1
            popup._current_search_query = args[0]

        popup._request_search = mock.Mock(side_effect=load)
        return popup

    def test_delete_in_search_field_never_deletes_history(self):
        popup = self.make_popup()
        widget = mock.Mock()
        widget.winfo_class.return_value = "Entry"
        popup._delete_selected(SimpleNamespace(widget=widget))
        popup._delete_item.assert_not_called()

    def test_pending_clear_rejects_all_row_actions_before_database_access(self):
        popup = self.make_popup()
        popup.db = mock.Mock()
        popup.db.get_entry.return_value = None
        popup._clear_pending = True
        PopupWindow._on_item_click(popup, 1)
        PopupWindow._toggle_pin(popup, 1)
        PopupWindow._delete_item(popup, 1)
        popup._paste_selected()
        popup._pin_selected()
        popup._delete_selected()
        self.assertEqual([], popup.db.mock_calls)
        popup._request_search.assert_not_called()
        popup._on_item_click.assert_not_called()
        popup._toggle_pin.assert_not_called()
        popup._delete_item.assert_not_called()
        popup._clear_pending = False
        popup._paste_selected()
        popup._on_item_click.assert_called_once_with(1)

    def test_keyboard_actions_do_not_use_selection_from_previous_search(self):
        for action, effect in (
            ("_paste_selected", "_on_item_click"),
            ("_delete_selected", "_delete_item"),
            ("_pin_selected", "_toggle_pin"),
        ):
            with self.subTest(action=action):
                popup = self.make_popup(query="new search")
                getattr(popup, action)()
                getattr(popup, effect).assert_not_called()
                popup._request_search.assert_called_once_with("new search", reset=True)
                popup.after_cancel.assert_called_once_with("pending-search")
                self.assertIsNone(popup._search_after_id)

    def test_mouse_paste_does_not_use_row_from_previous_search(self):
        popup = self.make_popup(query="new search")
        popup.db = mock.Mock()
        PopupWindow._on_item_click(popup, 1)
        popup.db.get_entry.assert_not_called()

    def test_current_search_selection_can_still_be_pasted(self):
        popup = self.make_popup(query="current", loaded_query="current")
        popup._paste_selected()
        popup._on_item_click.assert_called_once_with(1)
        popup._request_search.assert_not_called()

    def test_pin_and_delete_preserve_scroll_position(self):
        for action, _db_method in (("_toggle_pin", "toggle_pin"), ("_delete_item", "delete_entry")):
            with self.subTest(action=action):
                popup = object.__new__(PopupWindow)
                popup._visible = True
                popup._current_search_query = "current"
                popup._clear_pending = False
                popup._search_requested_query = "current"
                popup._search_pending = False
                popup._search_after_id = None
                popup.search_entry = mock.Mock()
                popup.search_entry.get.return_value = "current"
                popup.db = mock.Mock()
                popup._request_search = mock.Mock()
                getattr(PopupWindow, action)(popup, 1)
                popup._request_search.assert_called_once_with("current", preserve_scroll=True)


class InteractionTests(unittest.TestCase):
    def setUp(self):
        self.popup = popup = object.__new__(PopupWindow)
        popup.db = mock.Mock()
        popup.on_notice = mock.Mock()
        popup._ensure_current_search = lambda: True
        popup._request_search = mock.Mock()
        popup.paste_engine = mock.Mock()
        popup.close = mock.Mock()
        popup._current_search_query = "current"

    def test_partial_wheel_steps_accumulate_in_both_directions(self):
        popup = self.popup
        popup._canvas = mock.Mock()
        popup._wheel_delta = 0
        for delta in [-30, -30, -30, -60, 30, 60, 60]:
            popup._on_mousewheel(SimpleNamespace(delta=delta))
        self.assertEqual(popup._canvas.yview_scroll.call_args_list,
                         [mock.call(1, "units"), mock.call(-1, "units")])

    def test_non_key_edit_reads_value_after_tk_validation(self):
        popup = self.popup
        popup._visible = True
        popup._last_search_text = ""
        popup._search_pending = False
        popup._search_after_id = None
        popup.search_entry = mock.Mock()
        popup.after_idle = mock.Mock()
        popup.after = mock.Mock()
        self.assertTrue(popup._on_search_edit())
        popup.search_entry.get.assert_not_called()
        popup.search_entry.get.return_value = "新しい"
        popup.after_idle.call_args.args[0]()
        self.assertEqual(popup._last_search_text, "新しい")
        popup.after.assert_called_once_with(150, popup._do_search)

    def test_row_errors_leave_popup_open_without_paste(self):
        popup = self.popup
        for action, method in [(popup._toggle_pin, "toggle_pin"),
                               (popup._delete_item, "delete_entry"),
                               (popup._on_item_click, "get_entry")]:
            with self.subTest(method=method):
                getattr(popup.db, method).side_effect = sqlite3.OperationalError("private")
                popup.on_notice.reset_mock()
                action(1)
                popup.on_notice.assert_called_once()
                self.assertNotIn("private", popup.on_notice.call_args.args[0])
                popup.close.assert_not_called()
                popup.paste_engine.paste.assert_not_called()

    def test_missing_row_refreshes_query_without_paste(self):
        popup = self.popup
        popup.db.get_entry.return_value = None
        popup._on_item_click(1)
        popup._request_search.assert_called_once_with("current", preserve_scroll=True)
        popup.paste_engine.paste.assert_not_called()

    def test_failed_history_update_does_not_report_paste_failure(self):
        popup = self.popup
        popup.db.touch_entry.side_effect = sqlite3.OperationalError("private")
        with self.assertLogs("app.popup_window", level="WARNING") as messages:
            popup._handle_paste_completion(1, SimpleNamespace(success=True))
        self.assertNotIn("private", str(messages.output))
        popup.on_notice.assert_not_called()


class PopupPerfRobustnessTests(unittest.TestCase):
    """show() must not block on DB reads; preview decodes off the UI thread."""

    def test_poll_schedule_failure_does_not_raise(self):
        popup = object.__new__(PopupWindow)
        popup._thumb_cache = {}
        popup._visible = True
        popup._search_generation = 0
        popup._search_pending = False
        popup._search_requested_query = "old"
        popup._search_job = None
        popup._search_worker_running = False
        popup._search_lock = threading.Lock()
        popup._search_results = queue.Queue()
        popup._search_poll_after_id = None
        popup._loaded_limit = HISTORY_PAGE_SIZE
        popup.db = mock.Mock()
        popup.db.search_history_page.return_value = ([], 0)
        popup.after = mock.Mock(side_effect=RuntimeError("window closed"))

        class NoThread:
            def __init__(self, target, daemon):
                self.target = target

            def start(self):
                pass

        popup._search_thread_factory = NoThread
        # Must not raise: destroy-at-quit hits the unguarded after() call.
        popup._request_search("x", reset=True)
        self.assertTrue(popup._search_pending)
        self.assertIsNotNone(popup._search_job)

    def test_show_fetches_first_page_async_without_sync_db_read(self):
        popup = object.__new__(PopupWindow)
        popup._visible = False
        popup._prev_hwnd = None
        popup._last_search_text = "stale"
        popup._position_popup = mock.Mock()
        popup.search_entry = mock.Mock()
        popup._reset_clear_confirm = mock.Mock()
        popup._show_loading_placeholder = mock.Mock()
        popup._request_search = mock.Mock()
        popup._canvas = mock.Mock()
        popup.deiconify = mock.Mock()
        popup.lift = mock.Mock()
        popup.attributes = mock.Mock()
        popup.after = mock.Mock()
        popup.db = mock.Mock()
        with mock.patch("app.popup_window._get_cursor_pos", return_value=(100, 100)):
            PopupWindow.show(popup, prev_hwnd=55)
        popup.db.get_history_page.assert_not_called()
        popup.db.search_history_page.assert_not_called()
        popup._request_search.assert_called_once_with(None, reset=True)
        self.assertEqual(55, popup._prev_hwnd)
        self.assertTrue(popup._visible)

    def test_load_more_pending_refreshes_stale_search(self):
        popup = object.__new__(PopupWindow)
        popup._visible = True
        popup._search_pending = True
        popup._loaded_limit = HISTORY_PAGE_SIZE
        popup._total_items = 100
        popup._current_search_query = "q"
        popup._ensure_current_search = mock.Mock(return_value=False)
        popup._request_search = mock.Mock()
        PopupWindow._load_more_items(popup)
        popup._ensure_current_search.assert_called_once_with()
        popup._request_search.assert_not_called()

    def test_load_more_idle_loads_next_page(self):
        popup = object.__new__(PopupWindow)
        popup._ensure_current_search = mock.Mock(return_value=True)
        popup._visible = True
        popup._search_pending = False
        popup._loaded_limit = HISTORY_PAGE_SIZE
        popup._total_items = 100
        popup._current_search_query = "q"
        popup._request_search = mock.Mock()
        PopupWindow._load_more_items(popup)
        popup._request_search.assert_called_once_with("q", reset=False, preserve_scroll=True)

    def test_stale_preview_render_is_dropped_and_image_closed(self):
        popup = object.__new__(PopupWindow)
        popup._visible = True
        popup._preview_entry_id = "other"
        popup._preview_window = None
        img = mock.Mock()
        PopupWindow._render_image_preview(popup, "id", mock.Mock(), img)
        img.close.assert_called_once_with()
        self.assertIsNone(popup._preview_window)

    def test_preview_worker_hands_render_to_ui_thread(self):
        from PIL import Image as TestPILImage
        buf = io.BytesIO()
        TestPILImage.new("RGB", (600, 300), (255, 0, 0)).save(buf, format="PNG")
        popup = object.__new__(PopupWindow)
        popup._visible = True
        popup._preview_seq = 3
        popup._preview_results = queue.Queue()
        popup.db = mock.Mock()
        popup.db.get_image_data.return_value = buf.getvalue()
        generated = []
        popup.event_generate = lambda name, when="tail": generated.append((name, when))
        popup._render_image_preview = mock.Mock()
        PopupWindow._load_image_preview(popup, 7, mock.Mock(), 3)
        self.assertEqual([("<<ImagePreviewReady>>", "tail")], generated)
        popup._on_preview_ready()
        rendered = popup._render_image_preview.call_args
        self.assertEqual(7, rendered.args[0])
        self.addCleanup(rendered.args[2].close)
        self.assertEqual((300, 150), rendered.args[2].size)

    def test_invalid_images_do_not_reach_hover_or_thumbnail_rendering(self):
        from PIL import Image
        popup = object.__new__(PopupWindow)
        popup.db = mock.Mock()
        popup.event_generate = mock.Mock()
        popup._preview_results = queue.Queue()
        popup._thumb_cache = {}
        popup._search_generation = 1
        for fmt, byte_limit, pixel_limit in (("BMP", 1000, 16), ("PNG", 1, 16), ("PNG", 1000, 15)):
            with self.subTest(fmt=fmt, byte_limit=byte_limit, pixel_limit=pixel_limit):
                with io.BytesIO() as buf, Image.new("RGB", (4, 4)) as image:
                    image.save(buf, format=fmt)
                    popup.db.get_image_data.return_value = buf.getvalue()
                with mock.patch("app.config.MAX_IMAGE_BYTES", byte_limit), \
                    mock.patch("app.config.MAX_IMAGE_PIXELS", pixel_limit), \
                    mock.patch("app.popup_window.ImageTk.PhotoImage") as photo, \
                    mock.patch("app.popup_window.tk.Label"):
                    thumbs = popup._decode_page_thumbnails(([{"id": 7, "content_type": "image"}], 1), 1, set())
                    popup._load_image_preview(7, mock.Mock(), 1)
                    popup._create_thumbnail(mock.Mock(), 7, "#000")
                self.assertFalse(thumbs)
                self.assertTrue(popup._preview_results.empty())
                photo.assert_not_called()
                popup.event_generate.assert_not_called()

    def test_stale_preview_result_is_dropped_without_render(self):
        img = mock.Mock()
        popup = object.__new__(PopupWindow)
        popup._visible = True
        popup._preview_seq = 4
        popup._preview_results = queue.Queue()
        popup._preview_results.put((3, 7, mock.Mock(), img))
        popup._render_image_preview = mock.Mock()
        popup._on_preview_ready()
        popup._render_image_preview.assert_not_called()
        img.close.assert_called_once_with()

    def test_missing_worker_thumbnail_is_not_retried_on_tk(self):
        popup = object.__new__(PopupWindow)
        popup._items_inner = mock.Mock()
        popup.db = mock.Mock()
        entry = {"id": 7, "content_type": "image", "pinned": False, "preview": "Image", "timestamp": 1}
        with mock.patch("app.popup_window.tk.Frame"), mock.patch("app.popup_window.tk.Label"):
            popup._create_item_widget(entry, 0, decoded_thumbs={})
        popup.db.get_image_data.assert_not_called()

    def test_cached_thumbnail_releases_redundant_decoded_image(self):
        popup = object.__new__(PopupWindow)
        popup._thumb_cache = {}
        decoded = mock.Mock()
        with mock.patch("app.popup_window.tk.Label"):
            popup._create_thumbnail(mock.Mock(), 9, "#000", {9: "cached"}, decoded)
        self.assertEqual("cached", popup._thumb_cache[9])
        decoded.close.assert_called_once_with()

    def test_thumbnail_from_decoded_image_needs_no_db_read(self):
        from PIL import Image as TestPILImage
        popup = object.__new__(PopupWindow)
        popup._thumb_cache = {}
        popup.db = mock.Mock()
        pil_thumb = TestPILImage.new("RGB", (8, 8), (0, 255, 0))
        with mock.patch("app.popup_window.ImageTk.PhotoImage", return_value="tk-image") as photo, \
            mock.patch("app.popup_window.tk.Label", return_value=mock.Mock()):
            result = PopupWindow._create_thumbnail(popup, mock.Mock(), 9, "#000", None, pil_thumb)
        photo.assert_called_once_with(pil_thumb)
        self.assertEqual("tk-image", popup._thumb_cache[9])
        popup.db.get_image_data.assert_not_called()
        self.assertIsNotNone(result)

    def test_failed_completion_logs_cancel_reason(self):
        paste_engine = FakePasteEngine()
        popup = FakePopup(paste_engine)
        completion = PasteCompletion(
            target_hwnd=100,
            target_valid=True,
            focus_attempted=True,
            focus_succeeded=False,
            focus_error=None,
            send_input_count=0,
            expected_input_count=4,
            send_error=None,
            success=False,
            reason="focus_denied",
        )
        with self.assertLogs("app.popup_window", level="WARNING") as logs:
            PopupWindow._handle_paste_completion(popup, 1, completion)
        self.assertIn("focus_denied", "\n".join(logs.output))
        self.assertEqual([], popup.db.touched)
        self.assertEqual(["Copied to clipboard; automatic paste cancelled"], popup.notices)


if __name__ == "__main__":
    unittest.main()
