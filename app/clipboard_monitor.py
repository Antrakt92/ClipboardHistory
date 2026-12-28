import collections
import ctypes
import ctypes.wintypes
import io
import logging
import ntpath
import struct
import threading
import time as _time

import pywintypes
import win32clipboard
import winerror
from PIL import Image

from app.clipboard_access import try_open_clipboard
from app.config import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_RAW_IMAGE_BYTES

log = logging.getLogger(__name__)
CLIPBOARD_READ_KEY = "clipboard_read"
CLIPBOARD_RETRY_DELAYS = (0.2, 0.5, 1.0)
CLIPBOARD_BUSY_LOG_INTERVAL = 60
CLIPBOARD_READ_OK = "ok"
CLIPBOARD_READ_BUSY = "busy"
CLIPBOARD_READ_ERROR = "error"
# Paused, stopped, or superseded: nothing was recorded AND nothing failed.
# Consumers must leave the read-issue state untouched (unlike OK, which clears
# it: a pause must not wash away a real busy/error indicator unread).
CLIPBOARD_READ_SKIPPED = "skipped"
EXCLUDE_HISTORY_FORMAT = win32clipboard.RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing")
INCLUDE_HISTORY_FORMAT = win32clipboard.RegisterClipboardFormat("CanIncludeInClipboardHistory")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Fix DefWindowProcW argument/return types to handle large lparam values
user32.DefWindowProcW.argtypes = [
    ctypes.wintypes.HWND, ctypes.c_uint,
    ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM
]
user32.DefWindowProcW.restype = ctypes.wintypes.LPARAM  # LRESULT is pointer-sized (64-bit on x64)

user32.AddClipboardFormatListener.argtypes = [ctypes.wintypes.HWND]
user32.AddClipboardFormatListener.restype = ctypes.wintypes.BOOL
user32.RemoveClipboardFormatListener.argtypes = [ctypes.wintypes.HWND]
user32.RemoveClipboardFormatListener.restype = ctypes.wintypes.BOOL
user32.GetClipboardOwner.restype = ctypes.wintypes.HWND
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = ctypes.wintypes.DWORD
user32.GetWindowThreadProcessId.argtypes = [ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = ctypes.wintypes.DWORD
kernel32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD,
                                               ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = ctypes.wintypes.BOOL
kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

# Fix restype for functions returning pointer-sized values (default c_int truncates on x64)
kernel32.GetModuleHandleW.argtypes = [ctypes.wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = ctypes.wintypes.HMODULE
kernel32.GetCurrentThreadId.restype = ctypes.wintypes.DWORD
kernel32.GetLastError.restype = ctypes.wintypes.DWORD
user32.CreateWindowExW.argtypes = [
    ctypes.wintypes.DWORD, ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR,
    ctypes.wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ctypes.wintypes.HWND, ctypes.wintypes.HANDLE, ctypes.wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = ctypes.wintypes.HWND
user32.DestroyWindow.argtypes = [ctypes.wintypes.HWND]
user32.DestroyWindow.restype = ctypes.wintypes.BOOL
user32.RegisterClassW.argtypes = [ctypes.c_void_p]
user32.RegisterClassW.restype = ctypes.wintypes.ATOM
user32.UnregisterClassW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.HINSTANCE]
user32.UnregisterClassW.restype = ctypes.wintypes.BOOL
user32.PostThreadMessageW.argtypes = [
    ctypes.wintypes.DWORD,
    ctypes.c_uint,
    ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM,
]
user32.PostThreadMessageW.restype = ctypes.wintypes.BOOL

WM_CLIPBOARDUPDATE = 0x031D
WM_QUIT = 0x0012

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.wintypes.LPARAM,  # LRESULT (pointer-sized)
    ctypes.wintypes.HWND,
    ctypes.c_uint,
    ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM,
)


def _clipboard_owner_process_name():
    """Return an exact executable basename, or None when provenance is unknown."""
    owner = user32.GetClipboardOwner()
    if not owner:
        return None
    pid = ctypes.wintypes.DWORD()
    if not user32.GetWindowThreadProcessId(owner, ctypes.byref(pid)) or not pid.value:
        return None
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not process:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        length = ctypes.wintypes.DWORD(len(path))
        if not kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(length)):
            return None
        return ntpath.basename(path.value).casefold() or None
    finally:
        kernel32.CloseHandle(process)


class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.wintypes.HINSTANCE),
        ("hIcon", ctypes.wintypes.HICON),
        ("hCursor", ctypes.wintypes.HANDLE),
        ("hbrBackground", ctypes.wintypes.HBRUSH),
        ("lpszMenuName", ctypes.wintypes.LPCWSTR),
        ("lpszClassName", ctypes.wintypes.LPCWSTR),
    ]


class ClipboardMonitor:
    def __init__(self, on_new_content, on_status=None, timer_factory=None, should_record=None,
                 excluded_processes=()):
        self.on_new_content = on_new_content
        self.on_status = on_status
        self._should_record = should_record or (lambda: True)
        self._excluded_processes = frozenset(name.casefold() for name in excluded_processes)
        self._running = threading.Event()
        self._running.set()
        self._ignore_lock = threading.Lock()
        self._ignore_next = False
        # Verified sequence numbers of our own writes (monotonic; capped).
        # A notification whose current sequence is listed here is ours even
        # when several updates coalesce; anything else is foreign content.
        self._own_sequences = collections.deque(maxlen=8)
        self._hwnd = None
        self._thread_id = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._wndproc_ref = None  # prevent GC
        self.listener_registered = False
        self.startup_error_code = None
        self.startup_error_message = None
        self._timer_factory = timer_factory or threading.Timer
        self._retry_lock = threading.Lock()
        self._retry_timer = None
        self._retry_index = 0
        self._retry_generation = 0
        self._last_clipboard_warning = 0
        self._clipboard_read_issue_active = False

    def start(self):
        self._thread.start()

    def wait_ready(self, timeout=2):
        self._ready.wait(timeout)
        return self.listener_registered

    def stop(self, timeout=2):
        self._running.clear()
        self._cancel_clipboard_retry()
        self._ready.wait(timeout=1)  # ensure window is created before posting
        thread_id, self._thread_id = self._thread_id, None
        if thread_id and self._thread.is_alive():
            # Post WM_QUIT to the thread message queue (not a window) so
            # GetMessageW returns 0 and the message loop exits cleanly.
            # The id is cleared first so a later stop() cannot signal a
            # recycled thread id owned by someone else.
            user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
        if self._thread.is_alive():
            self._thread.join(timeout)

    def cancel_pending_read(self):
        """Pause invalidates in-flight work even if recording resumes quickly."""
        self._cancel_clipboard_retry()

    def prepare_write(self):
        # A foreign update may be waiting on a busy-clipboard retry. Cancel
        # first (bumping the generation retires the timer), then read: this
        # is the last chance to record content our own write is about to
        # overwrite. No pending retry means the clipboard holds already
        # recorded content (or our previous paste), which must NOT be re-read.
        generation, retry_index = self._cancel_clipboard_retry(only_pending=True)
        if retry_index is not None:
            result = self._read_clipboard_once(expected_generation=generation)
            if result == CLIPBOARD_READ_BUSY:
                # The write may also fail to open the clipboard. Retain the
                # remaining retry budget until the writer actually gets access.
                self._schedule_clipboard_retry(retry_index, expected_generation=generation)

    def set_ignore_next(self):
        self._cancel_clipboard_retry()
        with self._ignore_lock:
            self._ignore_next = True

    def set_own_sequence(self, sequence):
        """Register a verified sequence number of our own write.

        Afterwards the boolean suppression is redundant: our notification is
        recognized by sequence even when updates coalesce, while foreign
        updates arriving later are recorded. A falsy sequence (unverified
        write) keeps the legacy single-consume suppression.
        """
        with self._ignore_lock:
            if sequence:
                self._own_sequences.append(sequence)
                self._ignore_next = False

    def clear_ignore(self):
        with self._ignore_lock:
            self._ignore_next = False

    def _run(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = "ClipboardHistoryMonitor"
        self._wndproc_ref = WNDPROC(self._wnd_proc)
        wc = WNDCLASS()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = class_name

        class_registered = False
        try:
            if not user32.RegisterClassW(ctypes.byref(wc)):
                self._report_listener_failure("RegisterClassW")
                return
            class_registered = True
            HWND_MESSAGE = ctypes.wintypes.HWND(-3)
            self._hwnd = user32.CreateWindowExW(
                0, class_name, "ClipboardMonitorWindow",
                0, 0, 0, 0, 0,
                HWND_MESSAGE, None, hinstance, None
            )
            if not self._hwnd:
                self._report_listener_failure("CreateWindowExW")
                return
            if not user32.AddClipboardFormatListener(self._hwnd):
                self._report_listener_failure("AddClipboardFormatListener")
                return

            self.listener_registered = True
            self._notify_status("clipboard_listener")
            self._ready.set()
            msg = ctypes.wintypes.MSG()
            while self._running.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    if self._running.is_set():
                        self._report_listener_failure("GetMessageW" if ret < 0 else "Message loop", ret < 0)
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._running.clear()
            self._cancel_clipboard_retry()
            registered, self.listener_registered = self.listener_registered, False
            self._thread_id = None
            self._ready.set()
            if registered:
                user32.RemoveClipboardFormatListener(self._hwnd)
            if self._hwnd:
                user32.DestroyWindow(self._hwnd)
                self._hwnd = None
            if class_registered:
                user32.UnregisterClassW(class_name, hinstance)

    def _report_listener_failure(self, operation, with_error_code=True):
        self.startup_error_code = kernel32.GetLastError() if with_error_code else None
        self.startup_error_message = f"{operation} failed for clipboard monitor"
        log.error("%s, error=%s", self.startup_error_message, self.startup_error_code)
        self._notify_status(
            "clipboard_listener",
            "Clipboard listener unavailable",
            self.startup_error_message,
            self.startup_error_code,
        )

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_CLIPBOARDUPDATE:
            self._cancel_clipboard_retry()
            if self._consume_own_update():
                return 0
            self._read_clipboard()
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _consume_own_update(self):
        """True when this notification is our own verified write.

        Sequence match wins (coalesced updates included); the legacy boolean
        covers the write-to-register window and unverified writes. Anything
        else is foreign content and must be recorded.
        """
        with self._ignore_lock:
            if self._own_sequences:
                try:
                    current = user32.GetClipboardSequenceNumber()
                except (OSError, RuntimeError, ctypes.ArgumentError):
                    current = None
                if current and current in self._own_sequences:
                    return True
            if self._ignore_next:
                # Fallback until the clipboard write has a verified sequence.
                self._ignore_next = False
                return True
            return False

    def _read_clipboard(self):
        generation, _ = self._cancel_clipboard_retry()
        result = self._read_clipboard_once(expected_generation=generation)
        with self._retry_lock:
            if generation != self._retry_generation:
                return
        if result == CLIPBOARD_READ_OK:
            self._clear_clipboard_read_issue()
        elif result == CLIPBOARD_READ_BUSY:
            self._schedule_clipboard_retry(0, expected_generation=generation)
        elif result == CLIPBOARD_READ_SKIPPED:
            pass
        else:
            self._report_clipboard_read_error()

    def _read_clipboard_once(self, expected_generation=None):
        with self._retry_lock:
            generation = self._retry_generation
        if expected_generation is not None and expected_generation != generation:
            return CLIPBOARD_READ_SKIPPED
        if not self._running.is_set() or not self._should_record():
            return CLIPBOARD_READ_SKIPPED
        try:
            if not self._try_open_clipboard():
                return CLIPBOARD_READ_BUSY
            text_content = None
            raw_dib = None
            file_list = None
            already_closed = False
            try:
                sequence = user32.GetClipboardSequenceNumber()
                if not self._allows_history_capture():
                    return CLIPBOARD_READ_OK
                if self._excluded_processes:
                    # Fail closed when the clipboard owner cannot be identified.
                    owner_name = _clipboard_owner_process_name()
                    if owner_name is None or owner_name in self._excluded_processes:
                        return CLIPBOARD_READ_OK
                # Prefer text if available
                if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                    content = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                    if content and content.strip():
                        text_content = content

                # Check for file drop (CF_HDROP) if no text
                if text_content is None:
                    CF_HDROP = 15
                    if win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                        file_list = win32clipboard.GetClipboardData(CF_HDROP)

                # Check for image (CF_DIB) if no text and no files
                if text_content is None and file_list is None:
                    CF_DIB = 8
                    if win32clipboard.IsClipboardFormatAvailable(CF_DIB):
                        dib_data = win32clipboard.GetClipboardData(CF_DIB)
                        if self._is_raw_dib_size_allowed(dib_data):
                            raw_dib = bytes(dib_data)
            except pywintypes.error as exc:
                if exc.winerror == winerror.ERROR_CLIPBOARD_NOT_OPEN:
                    return CLIPBOARD_READ_BUSY
                raise
            finally:
                try:
                    win32clipboard.CloseClipboard()
                except pywintypes.error as exc:
                    if exc.winerror != winerror.ERROR_CLIPBOARD_NOT_OPEN:
                        raise
                    already_closed = True

            # A late 1418 need not discard a completed read. Only trust it if
            # the privacy checks and copied data still refer to the same update.
            if already_closed and (not sequence or user32.GetClipboardSequenceNumber() != sequence):
                return CLIPBOARD_READ_BUSY

            # Process outside clipboard lock
            if not self._running.is_set() or not self._should_record():
                return CLIPBOARD_READ_OK
            with self._retry_lock:
                if generation != self._retry_generation:
                    return CLIPBOARD_READ_SKIPPED
            captured = None
            if text_content:
                captured = (text_content, "text")
            elif file_list:
                # file_list is a tuple of file paths from CF_HDROP
                paths_text = "\n".join(file_list)
                if paths_text.strip():
                    captured = (paths_text, "file_paths")
            elif raw_dib:
                png_bytes = self._process_dib_image(raw_dib)
                if png_bytes:
                    captured = (png_bytes, "image")
            # Accept the current capture under the lock, but keep disk-backed storage
            # outside it so a slow commit cannot block paste suppression or shutdown.
            with self._retry_lock:
                accepted = (
                    captured and generation == self._retry_generation
                    and self._running.is_set() and self._should_record()
                )
            if accepted:
                self.on_new_content(*captured)
            return CLIPBOARD_READ_OK
        except Exception:
            log.exception("Error reading clipboard")
            return CLIPBOARD_READ_ERROR

    @staticmethod
    def _allows_history_capture():
        # Honor Windows' producer-supplied history opt-out before reading any content.
        if win32clipboard.IsClipboardFormatAvailable(EXCLUDE_HISTORY_FORMAT):
            return False
        if win32clipboard.IsClipboardFormatAvailable(INCLUDE_HISTORY_FORMAT):
            flag = win32clipboard.GetClipboardData(INCLUDE_HISTORY_FORMAT)
            return isinstance(flag, bytes) and len(flag) >= 4 and struct.unpack_from("<I", flag)[0] == 1
        return True

    @staticmethod
    def _try_open_clipboard(attempts=3, delay=0.05):
        return try_open_clipboard(win32clipboard, attempts=attempts, delay=delay)

    def _schedule_clipboard_retry(self, retry_index, expected_generation=None):
        with self._retry_lock:
            generation = self._retry_generation
        if expected_generation is not None and expected_generation != generation:
            return False
        if retry_index >= len(CLIPBOARD_RETRY_DELAYS):
            self._report_clipboard_read_exhausted()
            return False
        if not self._running.is_set():
            return False

        delay = CLIPBOARD_RETRY_DELAYS[retry_index]
        with self._retry_lock:
            if self._retry_timer is not None or generation != self._retry_generation:
                return False
            try:
                timer = self._timer_factory(
                    delay,
                    lambda: self._run_clipboard_retry(retry_index + 1, generation),
                )
                timer.daemon = True
                self._retry_timer = timer
                self._retry_index = retry_index
                timer.start()
                return True
            except (RuntimeError, OSError):
                self._retry_timer = None
        self._report_clipboard_read_error()
        return False

    def _run_clipboard_retry(self, retry_index, generation):
        with self._retry_lock:
            if generation != self._retry_generation:
                return
            self._retry_timer = None
        if not self._running.is_set():
            return
        result = self._read_clipboard_once(expected_generation=generation)
        with self._retry_lock:
            if generation != self._retry_generation:
                return
        if result == CLIPBOARD_READ_OK:
            self._clear_clipboard_read_issue()
        elif result == CLIPBOARD_READ_BUSY:
            self._schedule_clipboard_retry(retry_index, expected_generation=generation)
        elif result == CLIPBOARD_READ_SKIPPED:
            pass
        else:
            self._report_clipboard_read_error()

    def _cancel_clipboard_retry(self, *, only_pending=False):
        with self._retry_lock:
            if only_pending and self._retry_timer is None:
                return self._retry_generation, None
            self._retry_generation += 1
            generation = self._retry_generation
            timer = self._retry_timer
            retry_index = self._retry_index if timer is not None else None
            self._retry_timer = None
        if timer is not None:
            timer.cancel()
        return generation, retry_index

    def _report_clipboard_read_exhausted(self):
        now = _time.time()
        if now - self._last_clipboard_warning >= CLIPBOARD_BUSY_LOG_INTERVAL:
            self._last_clipboard_warning = now
            log.warning("Clipboard remained busy after retries; update was skipped")
        if not self._clipboard_read_issue_active:
            self._clipboard_read_issue_active = True
            self._notify_status(
                CLIPBOARD_READ_KEY,
                "Clipboard busy",
                "Could not get a stable clipboard read after several attempts.",
            )

    def _report_clipboard_read_error(self):
        now = _time.time()
        if now - self._last_clipboard_warning >= CLIPBOARD_BUSY_LOG_INTERVAL:
            self._last_clipboard_warning = now
            log.warning("Clipboard read failed with an unexpected error; update was skipped")
        if not self._clipboard_read_issue_active:
            self._clipboard_read_issue_active = True
            self._notify_status(
                CLIPBOARD_READ_KEY,
                "Clipboard read failed",
                "Could not read clipboard data due to an unexpected error.",
            )

    def _clear_clipboard_read_issue(self):
        if self._clipboard_read_issue_active:
            self._clipboard_read_issue_active = False
            self._notify_status(CLIPBOARD_READ_KEY)

    def _notify_status(self, key, title=None, detail=None, error_code=None):
        if self.on_status:
            self.on_status(key, title, detail, error_code)

    @staticmethod
    def _is_raw_dib_size_allowed(dib_data):
        if not dib_data:
            return False
        raw_size = len(dib_data)
        if raw_size > MAX_RAW_IMAGE_BYTES:
            log.debug(
                "DIB data too large before conversion (%d bytes > %d), skipping",
                raw_size,
                MAX_RAW_IMAGE_BYTES,
            )
            return False
        return True

    @staticmethod
    def _dib_dimensions(dib_data):
        if len(dib_data) < 40:
            log.debug("DIB data too short (%d bytes), skipping", len(dib_data))
            return None

        bi_size = struct.unpack_from('<I', dib_data, 0)[0]
        if bi_size < 40:
            log.debug("Invalid DIB header size %d, skipping", bi_size)
            return None

        width = struct.unpack_from('<i', dib_data, 4)[0]
        height = struct.unpack_from('<i', dib_data, 8)[0]
        if width <= 0 or height == 0:
            log.debug("Invalid DIB dimensions %dx%d, skipping", width, height)
            return None
        return width, abs(height)

    @classmethod
    def _is_dib_pixel_count_allowed(cls, dib_data):
        dimensions = cls._dib_dimensions(dib_data)
        if dimensions is None:
            return False
        width, height = dimensions
        pixel_count = width * height
        if pixel_count > MAX_IMAGE_PIXELS:
            log.debug(
                "DIB image too large (%d pixels > %d), skipping",
                pixel_count,
                MAX_IMAGE_PIXELS,
            )
            return False
        return True

    @classmethod
    def _process_dib_image(cls, dib_data):
        if not cls._is_raw_dib_size_allowed(dib_data):
            return None
        if not cls._is_dib_pixel_count_allowed(dib_data):
            return None

        png_bytes = cls._dib_to_png(dib_data)
        if not png_bytes:
            return None
        if len(png_bytes) > MAX_IMAGE_BYTES:
            log.debug(
                "PNG image too large after conversion (%d bytes > %d), skipping",
                len(png_bytes),
                MAX_IMAGE_BYTES,
            )
            return None
        return png_bytes

    @classmethod
    def _dib_to_png(cls, dib_data):
        try:
            # Validate the header through the shared helper instead of
            # re-parsing length/bi_size here.
            if cls._dib_dimensions(dib_data) is None:
                return None

            # Calculate correct pixel data offset from DIB header
            bi_size = struct.unpack_from('<I', dib_data, 0)[0]

            bit_count = struct.unpack_from('<H', dib_data, 14)[0]
            clr_used = struct.unpack_from('<I', dib_data, 32)[0]
            if clr_used == 0 and bit_count <= 8:
                clr_used = 1 << bit_count

            # Account for BI_BITFIELDS color masks (3 DWORDs after header)
            compression = struct.unpack_from('<I', dib_data, 16)[0]
            # Pillow's BMP RLE decoder can amplify small inputs into large allocations.
            if compression in (1, 2):  # BI_RLE8 / BI_RLE4
                log.debug("Skipping RLE-compressed clipboard image")
                return None
            masks_size = 0
            if compression in (3, 6) and bi_size == 40:  # BI_BITFIELDS / BI_ALPHABITFIELDS with BITMAPINFOHEADER
                masks_size = 12 if compression == 3 else 16

            bf_off_bits = 14 + bi_size + masks_size + clr_used * 4

            bmp_header = b'BM'
            bmp_header += (len(dib_data) + 14).to_bytes(4, 'little')
            bmp_header += b'\x00\x00\x00\x00'
            bmp_header += bf_off_bits.to_bytes(4, 'little')

            with io.BytesIO(bmp_header + dib_data) as src_buf:
                img = Image.open(src_buf, formats=("BMP",))
                try:
                    with io.BytesIO() as buf:
                        img.save(buf, format="PNG")
                        return buf.getvalue()
                finally:
                    img.close()
        except Exception:
            log.debug("Failed to convert DIB to PNG", exc_info=True)
            return None
