# Contributing to Clipboard History

[Overview](README.md) · [Usage and privacy reference](docs/REFERENCE.md)

## Checks

From a clean Windows checkout, follow the [installation steps](README.md#installation)
through dependency installation. Leave the app closed. Install Ruff in the
development environment, then run these checks in PowerShell.

```powershell
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: ruff==0.17.7
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m py_compile main.pyw
.\.venv\Scripts\python.exe -m compileall -q app tests tools
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m unittest discover -s tests
git diff --check
```

[Windows CI](.github/workflows/check.yml) runs the Python checks on 3.11 and 3.14.
Use CPython with Tcl/Tk and the Windows .NET Framework compiler. The launcher
test builds a temporary executable and starts a synthetic script. It does
not change your startup entry. For isolated tests point `APPDATA` and
`LOCALAPPDATA` at fresh temporary folders in the test process before import.

Use synthetic data only. Keep real clipboard contents, application data,
registry keys and autostart untouched. For manual checks use an isolated
Windows profile. See [the backlog](audit.md) for the live checks.

## Source layout

| Component | Role |
|---|---|
| `main.pyw` | Entry point, orchestrates all modules |
| `app/clipboard_monitor.py` | Listens for clipboard changes via Win32 `AddClipboardFormatListener` |
| `app/hotkey_manager.py` | Registers global `Ctrl+Shift+V` via Win32 `RegisterHotKey` (layout-independent) |
| `app/popup_window.py` | CustomTkinter popup with search, pin, delete, image preview |
| `app/paste_engine.py` | Sets clipboard content and simulates `Ctrl+V` in the target window |
| `app/database.py` | SQLite CRUD with thread-safe locking, image BLOB storage |
| `app/tray_icon.py` | System tray icon and menu via pystray |
| `app/autostart.py` | Windows registry auto-start management |
| `app/config.py` | Paths, privacy settings and legacy migration |
| `app/stored_image.py` | Size and format checks for stored PNG images |
| `app/startup_launcher.py` | Build and verify the Windows sign-in launcher |
| `tools/secure_compact.py` | Offline SQLite compaction and backup checks |

## Submit a change

Keep the change focused, add regression coverage for behavior fixes and list
the checks you ran. Clipboard, hotkey, tray, paste and autostart changes also
need Windows checks with synthetic data. Preserve privacy markers, cancellation
behavior, pinned entries and database migrations. Keep logs and real clipboard
content out of commits and public issues.
