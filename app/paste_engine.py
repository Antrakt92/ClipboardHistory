import ctypes
import ctypes.wintypes
import io
import logging
import threading
import time
from contextlib import closing
from dataclasses import dataclass

import pywintypes
import win32clipboard

from app.clipboard_access import try_open_clipboard
from app.stored_image import load_stored_png

user32 = ctypes.windll.user32
_count_formats = ctypes.WinDLL("user32", use_last_error=True).CountClipboardFormats
_count_formats.argtypes = []
_count_formats.restype = ctypes.c_int
kernel32 = ctypes.windll.kernel32

# Fix prototypes for x64 safety (default restype c_int truncates pointer-sized HWND)
user32.IsWindow.argtypes = [ctypes.wintypes.HWND]
user32.IsWindow.restype = ctypes.wintypes.BOOL
user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = ctypes.wintypes.HWND
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = ctypes.wintypes.DWORD
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.wintypes.SHORT
user32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
user32.SendInput.restype = ctypes.c_uint
kernel32.GetLastError.restype = ctypes.wintypes.DWORD
kernel32.GlobalSize.argtypes = [ctypes.wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t

log = logging.getLogger(__name__)

EXPECTED_INPUT_COUNT = 4
VK_CONTROL = 0x11
MODIFIER_KEYS = (0x10, VK_CONTROL, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, left/right Win
MODIFIER_RELEASE_TIMEOUT = 0.8
MODIFIER_POLL_INTERVAL = 0.02
VK_V = 0x56
SCAN_CONTROL = 0x1D
SCAN_V = 0x2F
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
# GlobalSize reports allocation capacity, which may include allocator padding.
CLIPBOARD_ALLOCATION_SLACK = 64 * 1024


def _confirmed_empty():
    # CountClipboardFormats returns zero for both failure and an empty clipboard.
    ctypes.set_last_error(0)
    return _count_formats() == 0 and ctypes.get_last_error() == 0


@dataclass(frozen=True, eq=False)
class PasteRequest:
    # Each selection has its own identity, even with an unchanged clipboard.
    sequence: int
    initially_empty: bool = False


@dataclass(frozen=True)
class ClipboardWriteResult:
    clipboard_set: bool
    sequence: int | None = None
    foreign_evidence: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class PasteStartResult:
    clipboard_set: bool
    started: bool
    content_type: str
    reason: str | None = None


@dataclass(frozen=True)
class PasteCompletion:
    target_hwnd: int | None
    target_valid: bool
    focus_attempted: bool
    focus_succeeded: bool | None
    focus_error: int | None
    send_input_count: int
    expected_input_count: int
    send_error: int | None
    success: bool
    reason: str | None = None


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.wintypes.WORD),
        ("wScan", ctypes.wintypes.WORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.wintypes.LONG),
        ("dy", ctypes.wintypes.LONG),
        ("mouseData", ctypes.wintypes.DWORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class INPUT(ctypes.Structure):
    class _INPUT(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]
    _fields_ = [
        ("type", ctypes.wintypes.DWORD),
        ("_input", _INPUT),
    ]


def _open_clipboard_retry(attempts=3, delay=0.05):
    """Try to open the clipboard with retries (another app may hold it briefly)."""
    opened = try_open_clipboard(win32clipboard, attempts=attempts, delay=delay)
    if not opened:
        log.warning("Failed to open clipboard after %d attempts", attempts)
    return opened


def _stored_png_to_dib(png_bytes):
    """Keep Pillow diagnostics and partial conversions away from clipboard writes."""
    try:
        with closing(load_stored_png(png_bytes)) as img, io.BytesIO() as buf:
            img.save(buf, format="BMP")
            return buf.getvalue()[14:]
    except Exception as error:
        raise ValueError("Invalid stored image") from error


class PasteEngine:
    def __init__(self, thread_factory=None):
        self._thread_factory = thread_factory or threading.Thread

        self._request_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._current_request = None
        self._stopped = False

    def begin_request(self):
        """Reserve the selection on the UI thread, before an image worker starts."""
        with self._request_lock:
            sequence = user32.GetClipboardSequenceNumber() if not self._stopped else 0
            request = PasteRequest(sequence, not self._stopped and not sequence and _confirmed_empty())
            if not self._stopped:
                self._current_request = request
            return request

    def stop(self):
        with self._request_lock:
            self._stopped = True
            self._current_request = None

    def _superseded(self, request):
        return self._stopped or (request is not None and request is not self._current_request)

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
        """Set clipboard and send Ctrl+V. Runs blocking part in a background thread."""
        if request is None:
            request = self.begin_request()
        if self._superseded(request):
            return PasteStartResult(False, False, content_type, "superseded")

        if content_type == "image":
            if not image_data:
                log.warning("Image paste requested without image data, aborting paste")
                return PasteStartResult(False, False, content_type, "clipboard_write_failed")
            write_result = self._set_clipboard_image(image_data, request, monitor)
        else:
            write_result = self._set_clipboard_text(content, request, monitor)
        if self._superseded(request):
            return PasteStartResult(write_result.clipboard_set, False, content_type, "superseded")
        if not write_result.clipboard_set:
            if not write_result.reason:
                log.warning("Failed to set clipboard data, aborting paste")
            return PasteStartResult(False, False, content_type, write_result.reason or "clipboard_write_failed")

        if not write_result.sequence:
            return PasteStartResult(
                clipboard_set=True,
                started=False,
                content_type=content_type,
                reason="clipboard_changed" if write_result.foreign_evidence else "clipboard_verification_failed",
            )

        # Run focus + keypress in a thread to avoid blocking Tk main loop
        try:
            self._thread_factory(
                target=self._run_paste_worker,
                args=(target_hwnd, on_complete, write_result.sequence, request),
                daemon=True,
            ).start()
        except (RuntimeError, OSError):
            log.warning("Automatic paste worker could not start")
            reason = self._clipboard_cancel_reason(write_result.sequence) or "worker_unavailable"
            return PasteStartResult(True, False, content_type, reason)
        return PasteStartResult(
            clipboard_set=True,
            started=True,
            content_type=content_type,
        )

    def _run_paste_worker(self, target_hwnd, on_complete, sequence, request):
        completion = self._focus_and_press(target_hwnd, expected_sequence=sequence, request=request)
        if on_complete:
            try:
                on_complete(completion)
            except Exception:
                log.exception("Paste completion callback failed")

    @staticmethod
    def _make_key_input(vk, scan, flags=0):
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp._input.ki.wVk = vk
        inp._input.ki.wScan = scan
        inp._input.ki.dwFlags = flags
        return inp

    @staticmethod
    def _clipboard_cancel_reason(expected_sequence):
        if expected_sequence is None:
            return None
        # A zero sequence cannot establish that the clipboard changed.
        current = user32.GetClipboardSequenceNumber() if expected_sequence else 0
        if not current:
            return "clipboard_verification_failed"
        if current != expected_sequence:
            return "clipboard_changed"
        return None

    def _focus_and_press(self, target_hwnd, expected_sequence=None, request=None):
        target_valid = bool(target_hwnd and user32.IsWindow(target_hwnd))
        focus_attempted = False
        focus_succeeded = None
        focus_error = None
        modifiers_released = False

        # A queued worker can start after another app has copied something.
        # Avoid stealing focus when the paste is already cancelled.
        before_focus = self._clipboard_cancel_reason(expected_sequence)
        if target_valid and not before_focus and not self._superseded(request):
            focus_attempted = True
            result = user32.SetForegroundWindow(target_hwnd)
            focus_succeeded = bool(result)
            if not result:
                focus_error = kernel32.GetLastError()
                log.warning(
                    "SetForegroundWindow failed for hwnd %s, error=%s",
                    target_hwnd,
                    focus_error,
                )
        if target_valid and focus_succeeded:
            time.sleep(0.15)
            modifiers_released = self._wait_for_modifier_release()
            # Revalidate HWND after the delay: the window may have closed and its handle reused.
            target_valid = bool(target_hwnd and user32.IsWindow(target_hwnd))

        # Windows can deny activation or the user can switch windows during the delay.
        # Never inject a saved clipboard item into an unconfirmed foreground target.
        reason = None
        if not target_valid:
            reason = "invalid_target"
        elif not focus_succeeded:
            reason = "focus_denied"
        elif not modifiers_released:
            reason = "modifiers_held"
        elif user32.GetForegroundWindow() != target_hwnd:
            reason = "focus_changed"

        # Even if focus was lost, do not tell the user their copy is available
        # for manual paste when its sequence no longer matches or cannot be read.
        reason = before_focus or self._clipboard_cancel_reason(expected_sequence) or reason
        if reason is None:
            # Recheck all three immediately before injection. Never release user-held keys.
            if any(user32.GetAsyncKeyState(key) & 0x8000 for key in MODIFIER_KEYS):
                reason = "modifiers_held"
            elif user32.GetForegroundWindow() != target_hwnd:
                reason = "focus_changed"
            reason = self._clipboard_cancel_reason(expected_sequence) or reason
        # Keep cancellation and the final injection mutually exclusive.
        with self._request_lock:
            if self._superseded(request):
                reason = "superseded"
            if reason is None:
                sent = self._send_input()
        if reason is not None:
            return PasteCompletion(
                target_hwnd=target_hwnd,
                target_valid=target_valid,
                focus_attempted=focus_attempted,
                focus_succeeded=focus_succeeded,
                focus_error=focus_error,
                send_input_count=0,
                expected_input_count=EXPECTED_INPUT_COUNT,
                send_error=None,
                success=False,
                reason=reason,
            )

        success = sent == EXPECTED_INPUT_COUNT
        send_error = None
        if not success:
            send_error = kernel32.GetLastError()
            log.warning(
                "SendInput sent %s/%s events, error=%s",
                sent,
                EXPECTED_INPUT_COUNT,
                send_error,
            )

        return PasteCompletion(
            target_hwnd=target_hwnd,
            target_valid=target_valid,
            focus_attempted=focus_attempted,
            focus_succeeded=focus_succeeded,
            focus_error=focus_error,
            send_input_count=sent,
            expected_input_count=EXPECTED_INPUT_COUNT,
            send_error=send_error,
            success=success,
            reason=None if success else "send_input_incomplete",
        )

    def _send_input(self):
        # Ctrl+V via SendInput (more reliable than deprecated keybd_event)
        inputs = (INPUT * EXPECTED_INPUT_COUNT)(
            self._make_key_input(VK_CONTROL, SCAN_CONTROL),
            self._make_key_input(VK_V, SCAN_V),
            self._make_key_input(VK_V, SCAN_V, KEYEVENTF_KEYUP),
            self._make_key_input(VK_CONTROL, SCAN_CONTROL, KEYEVENTF_KEYUP),
        )
        return user32.SendInput(
            EXPECTED_INPUT_COUNT,
            ctypes.byref(inputs),
            ctypes.sizeof(INPUT),
        )

    @staticmethod
    def _wait_for_modifier_release():
        # SendInput preserves existing key state. Wait for physical release so
        # Ctrl+Shift+V does not become a different shortcut or release held Ctrl.
        deadline = time.monotonic() + MODIFIER_RELEASE_TIMEOUT
        while any(user32.GetAsyncKeyState(key) & 0x8000 for key in MODIFIER_KEYS):
            if time.monotonic() >= deadline:
                return False
            time.sleep(MODIFIER_POLL_INTERVAL)
        return True

    def _set_clipboard_text(self, content, request, monitor):
        return self._write_clipboard(content, win32clipboard.CF_UNICODETEXT, request, monitor)

    def _set_clipboard_image(self, png_bytes, request, monitor):
        try:
            dib_data = _stored_png_to_dib(png_bytes)
        except ValueError:
            log.debug("Stored image could not be converted for paste")
            return ClipboardWriteResult(False)
        return self._write_clipboard(dib_data, win32clipboard.CF_DIB, request, monitor)

    def _before_write_cancel_reason(self, request):
        # A fresh Windows session may have no sequence until its first copy.
        # Recheck under OpenClipboard too. Never relax verification after writing.
        if not request.sequence and request.initially_empty:
            if user32.GetClipboardSequenceNumber():
                return "clipboard_changed"
            if _confirmed_empty():
                return None
            return "clipboard_verification_failed"
        return self._clipboard_cancel_reason(request.sequence)

    def _write_clipboard(self, data, content_format, request, monitor):
        # Serialize suppression through readback, without blocking a new selection
        # while older image data is still being decoded.
        with self._write_lock:
            if self._superseded(request):
                return ClipboardWriteResult(False, reason="superseded")
            reason = self._before_write_cancel_reason(request)
            if reason:
                return ClipboardWriteResult(False, reason=reason)
            if monitor:
                monitor.prepare_write()
            armed = False
            written = False
            try:
                if not _open_clipboard_retry():
                    return ClipboardWriteResult(False)
                try:
                    with self._request_lock:
                        if self._superseded(request):
                            return ClipboardWriteResult(False, reason="superseded")
                        reason = self._before_write_cancel_reason(request)
                        if reason:
                            return ClipboardWriteResult(False, reason=reason)
                        if monitor:
                            monitor.set_ignore_next()
                            armed = True
                        win32clipboard.EmptyClipboard()
                        if content_format == win32clipboard.CF_DIB:
                            win32clipboard.SetClipboardData(content_format, data)
                        else:
                            win32clipboard.SetClipboardText(data, content_format)
                        written = True
                finally:
                    win32clipboard.CloseClipboard()
            except (pywintypes.error, RuntimeError, OSError, ValueError, TypeError, OverflowError, MemoryError):
                if written:
                    # The write already happened. Keep one-shot suppression but
                    # do not inject Ctrl+V without a verified post-close sequence.
                    return ClipboardWriteResult(True)
                if armed:
                    monitor.clear_ignore()
                log.error("Failed to write clipboard data")
                return ClipboardWriteResult(False)
            sequence, foreign = self._capture_written_sequence(content_format, data)
            if monitor:
                if sequence:
                    monitor.set_own_sequence(sequence)
                elif foreign:
                    monitor.clear_ignore()
            return ClipboardWriteResult(True, sequence, foreign)

    @staticmethod
    def _capture_written_sequence(content_format, expected_content):
        # Closing a write can synthesize formats and advance the sequence. Reopen
        # read-only and confirm our payload before trusting the post-close sequence.
        # Returns (sequence|None, foreign_evidence): True only when the clipboard
        # observably holds someone else's content (missing format or different
        # bytes) as opposed to a busy clipboard or allocator-size effects.
        try:
            # Another process can briefly own the clipboard immediately after
            # our close. Retry the readback while still validating exact bytes.
            if not _open_clipboard_retry(attempts=3, delay=0.025):
                return None, False
            try:
                if not win32clipboard.IsClipboardFormatAvailable(content_format):
                    return None, True
                expected_size = (
                    len(expected_content.encode("utf-16-le", errors="surrogatepass")) + 2
                    if content_format == win32clipboard.CF_UNICODETEXT else len(expected_content)
                )
                handle = win32clipboard.GetClipboardDataHandle(content_format)
                if kernel32.GlobalSize(handle) > expected_size + CLIPBOARD_ALLOCATION_SLACK:
                    return None, False
                if win32clipboard.GetClipboardData(content_format) != expected_content:
                    return None, True
                return user32.GetClipboardSequenceNumber() or None, False
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            log.debug("Clipboard changed or became unavailable after writing", exc_info=True)
            return None, False
