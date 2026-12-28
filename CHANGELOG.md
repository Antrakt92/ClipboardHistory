# Changelog

## 2.0.5 — 2026-12-28

### Paste after sign-in

- Fixed a problem that blocked pasting a saved item before the first copy
  after signing in to Windows. ClipboardHistory now checks that the clipboard
  is still empty before writing. A newer copy still cancels the paste.

## 2.0.4 — 2026-12-28

### Maintenance

- Updated the Windows startup launcher's file and assembly versions to
  2.0.4.0. Clipboard capture, history storage, search and paste behavior
  are unchanged from 2.0.3.

## 2.0.3 — 2026-12-28

### History and recovery

- Startup preserves SQLite recovery files beside a zero-byte history database,
  including during migration. Keep the files together if startup stops.
- Long copies use less temporary memory for deduplication. Previews skip
  leading whitespace. Copies with invalid Unicode, embedded NUL or a blank
  stored prefix are skipped.

### Search and clipboard

- Search now follows edits made without a key release. Small wheel movements
  accumulate, and failed row operations leave the window open with a notice.
- Pausing while the clipboard is busy cancels the pending read. The status
  follows changes between busy, failed and successful reads, including a
  final retry before a paste.
- A delayed paste checks for a newer copy before it tries to activate the
  destination window.

### Startup and shutdown

- Missing or damaged tray artwork falls back to an in-memory icon. If the
  tray fails, the app retries once and then exits if controls remain unavailable.
- An unexpected exit from the window loop now stops background services,
  closes history and releases the single-instance lock.

## 2.0.2 — 2026-12-28

### Capture and paste

- A delayed image paste no longer overwrites a newer copy or selection.
  Quitting cancels pending automatic input. A failed paste worker now
  reports when the selected item was copied but could not be pasted.
- Pausing cancels in-flight reads. The tray reports unexpected clipboard
  listener or hotkey shutdowns.

### History and search

- Clear confirmations expire after two seconds even if the UI is busy.
  Row actions are blocked during a clear, and failed clears show a notice.
- Corrected stale search results and pagination while typing. The popup
  reuses cached thumbnails and skips decoding obsolete results.
- Copying the latest item again renews its timestamp without creating
  another row. Startup now enforces the 500-entry unpinned limit as well as
  expiry. Pins are exempt from both limits.

### Startup and recovery

- Duplicate keys in privacy settings now stop startup. Keep one value per
  key. Preserve any orphaned legacy SQLite files if migration stops.
- Fixed autostart detection through directory junctions and preserved the
  previous launcher if publishing its update fails. Application logs omit
  raw exception details. Offline compaction rejects linked journal files.

## 2.0.1 — 2026-12-28

- Fixed a problem where new copies could disappear from history and the popup
  showed **Clipboard read failed**. If Windows reports that the clipboard
  already closed, Clipboard History keeps a completed read only when it can
  confirm the contents stayed the same.
- If access is lost during a read or the copy cannot be verified, the app
  retries up to three times and checks privacy settings on each attempt.

## 2.0.0 — 2026-12-12

### Upgrading

- Clipboard History now requires **64-bit Python 3.11 or newer with Tcl/Tk**
  on Windows 10 or 11. Earlier versions supported Python 3.8. If you have
  an older environment, quit the tray app and create a fresh virtual
  environment with a supported interpreter before installing the requirements.
  If the interpreter path changed, re-enable Start with Windows as needed.
- If you use `privacy.json`, check that `excluded_processes` contains exact
  executable names. Replace wildcards and reserved Windows device names
  before upgrading. Invalid exclusions prevent startup.
- The minimum Pillow version changed from 10.0.0 to 13.0.0 and the minimum
  CustomTkinter version from 5.2.0 to 6.0.0. This release runs from Python
  source. Keep your existing history and privacy settings in place.

### History and recovery

- Failed writes roll back cleanly. Migration verifies the copied history and
  preserves recovery files if it cannot finish. Startup stops when it finds
  orphaned SQLite files that need attention.
- Offline compaction checks the snapshot and saved rows before replacing a
  closed database. It stops if the source changes or a safe replacement
  cannot be confirmed.
- Duplicate detection now uses consistent ordering. Search results stay
  current when clearing history or loading previews fails.

### Capture and paste

- Clipboard History skips RLE-compressed bitmaps and limits how much memory
  stored images can use during preview and paste. An unreadable image no
  longer blocks the rest of the history.
- Automatic paste cancels when the clipboard state cannot be verified.
  Hotkey retries no longer leave a delayed registration running after a
  timeout. Tray and startup messages reflect the current state.

### Maintenance

- Added Windows checks for Python 3.11 and 3.14 and automatic dependency
  checks. Updated the installation, privacy and recovery guides.

## 1.1.0 — 2026-09-26

- Suppress paste self-capture by clipboard sequence number instead of a
  single flag: foreign updates arriving during our own write are recorded,
  rapid double-pastes are both consumed, and unverified writes keep the
  legacy single-consume behavior. A readback that provably saw foreign
  content drops suppression so the other copy is saved.
- Rescue a retry-pending foreign copy before overwriting it on paste, and
  revalidate the target window plus clipboard sequence immediately before
  injecting keys. Refusing focus, changed clipboard, or held modifiers cancel
  safely with distinct reasons.
- Never wipe the clipboard for an image row without image bytes; pause
  handling no longer clears a live read issue; busy read failures are
  distinguished from empty results in search.
- Decode image previews and page thumbnails off the UI thread and hand them
  over through a queue; show the popup instantly with a placeholder while the
  first page loads asynchronously; run history clearing in a worker with a
  busy state; refresh stale results instead of silently dropping Load-more
  clicks; keep scroll position across pin and delete.
- Search large histories with an exact-substring fast path ahead of Unicode
  case folding (measured about 4x faster on matching rows with identical
  totals); add `tests/benchmark_search.py` for revision-to-revision
  comparison.
- Add the offline `tools/secure_compact.py` workflow (closed-database guard,
  integrity checks, timestamped backup, atomic replace, dry run by default)
  and document that clearing history reuses free pages without forensic
  erasure; checkpoint after explicit clearing; single-source retention bounds
  in `app.config`.
- Report an orphaned autostart stamp honestly when its launcher still exists;
  log dropped tray notices; retry a transient hotkey conflict from the tray;
  distinguish "clipboard changed" paste cancellations in notices.
- A reported transient duplicate popup on drag was investigated end to end:
  single-instance mutex, single popup object, and creation paths were
  verified, with no second process or window-creation path found; single-popup
  behavior is now pinned by a regression test.
- Bump the branded autostart launcher to version 1.1.0.
- 247 automated tests pass (up from 196), plus compile, whitespace, and
  lint-at-baseline checks. Real clipboard, tray, focus, display scaling, and
  Windows sign-in behavior still need manual checks; see `audit.md`.
