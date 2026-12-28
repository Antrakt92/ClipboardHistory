# Clipboard History reference

[Overview](../README.md) · [Contributing](../CONTRIBUTING.md)

## Using the popup, autostart and privacy settings

[Install or update the app](../README.md#installation) before starting it.
Use the tray's **Show History** action or **Ctrl+Shift+V** to open the popup.
**Pause recording** skips new captures until you resume or quit. It does not
remove previous entries. Each start begins with recording enabled.
Pausing also cancels pending capture retries and invalidates reads in
progress. An unexpected listener exit appears in the tray status. If the
hotkey stops responding, choose **Show History** to retry registration.

Windows autostart uses a small `ClipboardHistory.exe` launcher with the app's name
and clipboard icon, so the entry no longer inherits Python's branding. Enabling
autostart builds it locally from `app/assets/ClipboardHistoryLauncher.cs` using
Windows' existing .NET Framework compiler; no packages are downloaded. The launcher
and build metadata live under `%LOCALAPPDATA%\ClipboardHistory\Launcher` and start
the same Python environment and `main.pyw` without a console. Build failure leaves
the previous startup entry untouched. Legacy Python entries remain recognized;
switching autostart on writes the branded entry. The tray checks that the branded
launcher and its build metadata still match; toggle autostart on to rebuild a
missing or changed launcher. An already running process keeps
its loaded code until its next restart.

The popup is created on its first use, keeping Windows sign-in startup lighter. Later openings reuse the same window. Auto-paste is cancelled if the target window cannot be activated, focus changes, or another app changes the clipboard during the paste delay. If Ctrl, Shift, Alt, or a Windows key is still held, auto-paste waits up to 0.8 seconds for release and cancels if it stays held. This prevents held hotkey keys from turning the paste into another shortcut. A tray notice distinguishes a failed copy from a successful copy whose automatic paste was cancelled; notices do not include clipboard content.

While editing a search, `Delete` edits the query; use the row's `Del` action to delete an entry. Search runs outside the popup's UI thread. Actions on old results are blocked until the current search completes; select the desired result after the refresh.

Selecting a newer entry cancels an older pending paste. A clipboard change
while an image is being prepared cancels that write. Quitting cancels
pending automatic input.

Popup placement accounts for Windows display scaling and reduces its size when the monitor work area is smaller than the normal window.

At the bottom of the popup, **Clear unpinned** keeps pinned entries.
**Delete all** includes pins. Press the same button twice within two seconds
to confirm. The search field does not limit either action.
Row actions are blocked while the clear operation runs.

## Privacy and retention

Recording pause skips clipboard reads and image conversion. Entries marked with `ExcludeClipboardContentFromMonitorProcessing` or `CanIncludeInClipboardHistory=0` are also skipped; these are the [Windows clipboard-history privacy formats](https://learn.microsoft.com/en-us/windows/win32/dataxchg/clipboard-formats#cloud-clipboard-and-clipboard-history-formats). Apps must supply these markers for them to take effect. History is stored locally in `%APPDATA%\ClipboardHistory\clipboard_history.db`.

For a shorter retention period or process exclusions, create `%APPDATA%\ClipboardHistory\privacy.json` and restart the app. For example:

```json
{"retention_days": 7, "excluded_processes": ["PrivateApp.exe"]}
```

Use an integer retention of 1–365 days (default 30) and up to 64 exact
executable names, matched without regard to case. Paths and wildcards are
invalid. Invalid settings, including duplicate JSON keys, prevent capture at startup. When exclusions are set,
an unknown owner also prevents capture. A shared browser or helper process may
own the clipboard on behalf of several sources.

Pins do not expire. Unpinning keeps the current timestamp and may trigger
immediate removal if the 500-entry unpinned limit is exceeded. A successful
paste refreshes the entry timestamp. Expiration runs at startup and on new
entries at most once per hour. Clearing history does not securely erase old data.
Copying the latest item again refreshes its timestamp without creating
a duplicate. Startup also removes the oldest excess unpinned entries
if the history exceeds the 500-entry limit.

## Storage and recovery

When upgrading from a version that stored `clipboard_history.db` beside the application, the first migration creates a verified snapshot in the new location. The original database and any sidecar files remain as a recovery copy. Clearing the current history does not erase that old copy; remove it manually only after confirming the migrated history is complete and closing any old application instance. If migration fails, startup stops and records the error in the application log.

Text entries store up to 50,000 characters, so search and paste cover that stored prefix. Longer entries explicitly show `First 50,000 of … chars` in their row. Newly copied files are labeled `FILE PATHS (text)`; selecting one pastes the saved paths as text, not the files themselves. Entries saved by older versions remain ordinary text rows. SQLite reuses freed pages, so clearing history may leave the file size unchanged.
New text copies are skipped if the stored prefix is blank, the text contains
an embedded NUL or it cannot be encoded as valid UTF-8. A missing or
zero-byte database with a journal, WAL or shared-memory file blocks startup.
If startup reports orphaned SQLite files, keep the database, journals and
recovery copies together for recovery. Do not delete them to force startup.

### Optional offline compaction

Close the app and any other database clients. In PowerShell from the checkout,
use this read-only preview on the database you intend to maintain.

```powershell
.\.venv\Scripts\python.exe tools\secure_compact.py --db "$env:APPDATA\ClipboardHistory\clipboard_history.db"
```

Without `--yes` the tool makes no backup or replacement. For an actual
compaction, append `--yes`. Allow space for both a backup and a rebuilt copy.
The tool checks database integrity and compares the history rows with its
snapshot before and after replacement. It keeps a dated backup by default.
Treat backups, migration copies and quarantined files as private history.

Use a regular file with one name. Links, active journals, a changed source or
unsupported guarded replacement can stop the operation. On failure keep any
backup and inspect the reported state before retrying. Compaction reclaims
space in the active file. It cannot erase old bytes on the device.

## Verification and historical measurements

The [December review](audit-2026-12-28.md) covers paste cancellation,
recovery, search, retention, startup and the limits of automated testing.

Use the [current Windows checks](../CONTRIBUTING.md#checks). The dated reports
below describe earlier revisions. Run historical comparisons only against a
reviewed, trusted revision in a disposable checkout with synthetic data.

The [September 5 audit](audit-2026-09-05.md) covers search and keyboard safety, modifier-aware pasting, a consistent page/count query, measured search costs, and remaining Windows smoke checks.

The [September audit report](audit-2026-09-03.md) records the fixes, synthetic startup measurements, and remaining manual Windows checks. To repeat its isolated startup comparison, run `python tests/benchmark_startup.py 92a8e315c5ed23b893f7fbba12fa9a4082875651`. The benchmark mocks application services and does not read or modify the real clipboard or history database.

The [follow-up audit](audit-followup-2026-09-03.md) covers additional hotkey, popup, and persistence fixes. The [storage report](audit-storage-2026-09-03.md) records historical synthetic measurements of the former compaction behavior. Full integrity checks remain enabled.
