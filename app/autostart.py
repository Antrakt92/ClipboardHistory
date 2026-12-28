import ctypes
import ctypes.wintypes
import logging
import os
import subprocess
import sys
import winreg
from pathlib import PureWindowsPath

from app.config import AUTOSTART_KEY, AUTOSTART_NAME, SCRIPT_PATH
from app.startup_launcher import ensure_launcher, launcher_is_current, launcher_path

log = logging.getLogger(__name__)


shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32
shell32.CommandLineToArgvW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.wintypes.LPWSTR)
kernel32.LocalFree.argtypes = [ctypes.wintypes.HLOCAL]
kernel32.LocalFree.restype = ctypes.wintypes.HLOCAL


def _get_pythonw_path():
    python_dir = os.path.dirname(sys.executable)
    pythonw = os.path.join(python_dir, "pythonw.exe")
    if os.path.exists(pythonw):
        return pythonw
    return sys.executable


def _build_autostart_command(python_path=None, script_path=None, launcher=None):
    python_path = python_path or _get_pythonw_path()
    script_path = script_path or SCRIPT_PATH
    parts = [python_path, script_path]
    if launcher is not None:
        parts.insert(0, str(launcher))
    return subprocess.list2cmdline(parts)


def _split_command_line(command):
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        return None

    argc = ctypes.c_int()
    argv = shell32.CommandLineToArgvW(command, ctypes.byref(argc))
    if not argv:
        return None
    try:
        return [argv[i] for i in range(argc.value)]
    finally:
        kernel32.LocalFree(argv)


def _normalized_path(path):
    path = os.path.expandvars(path)
    if not PureWindowsPath(path).is_absolute():
        return None
    return os.path.normcase(os.path.normpath(path))


def _same_path(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    left, right = _normalized_path(left), _normalized_path(right)
    if not left or not right:
        return False
    if left == right:
        return True
    # A checkout can be opened through a directory junction. Do not probe
    # arbitrary network shares while rendering the tray menu.
    if left.startswith("\\\\") or right.startswith("\\\\"):
        return False
    if os.path.basename(left) != os.path.basename(right):
        return False
    try:
        return os.path.normcase(os.path.realpath(os.path.dirname(left))) == os.path.normcase(
            os.path.realpath(os.path.dirname(right))
        )
    except (OSError, ValueError):
        return False


def _expected_autostart_parts(command, python_path=None, script_path=None):
    parts = _split_command_line(command)
    if not parts or len(parts) not in (2, 3):
        return None
    if len(parts) == 3 and not _same_path(parts[0], str(launcher_path())):
        return None
    expected_python = python_path or _get_pythonw_path()
    script_path = script_path or SCRIPT_PATH
    if _same_path(parts[-2], expected_python) and _same_path(parts[-1], script_path):
        return parts
    return None


def is_autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_READ) as key:
            command, value_type = winreg.QueryValueEx(key, AUTOSTART_NAME)
            if value_type not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                return False
            parts = _expected_autostart_parts(command)
            if not parts:
                return False
            if len(parts) == 3:
                if launcher_is_current(launcher_path()):
                    return True
                # Orphaned build stamp, but the entry points at an existing
                # launcher: Windows will still launch it, so report enabled
                # rather than pretending autostart is off. Toggling rebuilds.
                if os.path.isfile(launcher_path()):
                    log.warning("Autostart launcher stamp is missing or stale; entry still active")
                    return True
                return False
            return True
    except (FileNotFoundError, OSError):
        return False


def enable_autostart():
    try:
        cmd = _build_autostart_command(launcher=ensure_launcher())
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
        return True
    except (OSError, subprocess.SubprocessError):
        log.warning("Failed to enable autostart", exc_info=True)
        return False


def disable_autostart():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, AUTOSTART_NAME)
        return True
    except FileNotFoundError:
        return True  # already absent — success
    except OSError:
        log.warning("Failed to disable autostart", exc_info=True)
        return False


def toggle_autostart():
    if is_autostart_enabled():
        return disable_autostart()
    return enable_autostart()
