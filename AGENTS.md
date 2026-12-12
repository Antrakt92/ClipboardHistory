# Clipboard History

Windows desktop app. `main.pyw` acquires the single-instance mutex at import.
Read [README](README.md) and the [open backlog](audit.md) before planning.
For behavior or storage changes also read [the reference](docs/REFERENCE.md)
and the [component map and checks](CONTRIBUTING.md). Dated audits are historical.

## Working safely

- Use synthetic content and temporary databases. Never inspect a personal
  clipboard, history, privacy file, log or backup for routine verification.
  Keep payloads, paths from copied files and raw decoder errors out of logs,
  tests, commits and issue reports.
- Mock the mutex before loading `main.pyw` and isolate Win32, Tk, registry and
  launcher effects in tests. Redirect `APPDATA` and `LOCALAPPDATA` before
  imports. An old database next to the entry point is a separate migration
  source. For live checks use a disposable Windows session and a clean copy.
- Starting capture, restarting the personal app, changing autostart, clearing
  history or compacting a real database requires a specific user request.
  Never remove recovery files to get past a startup or maintenance refusal.

## Change boundaries

- In `app/clipboard_monitor.py` preserve opt-out markers, pause, exclusions,
  unknown-owner handling, bounded DIB conversion and suppression of our own
  writes. Copied file paths are text. Keep the distinction visible on paste.
- In `app/paste_engine.py` preserve focus, modifier and clipboard sequence checks.
  Never send input after cancellation. Keep Tk work on the UI thread, reject
  stale search results and bound stored PNG decoding through `app/stored_image.py`.
- In `app/config.py` and `app/database.py` preserve pins, transaction rollback,
  verified migration and SQLite recovery files. Treat `tools/secure_compact.py`
  as offline maintenance. Test with an explicit synthetic `--db` even for dry runs.

## Verification

For prose alone check links, commands, facts and `git diff --check`. For code
changes reproduce the failure, add focused regressions and run the complete
[Windows checks](CONTRIBUTING.md#checks) from the repository root. Check both
Python versions in [CI](.github/workflows/check.yml) for compatibility changes.
Review changed and untracked files for private artifacts before staging.

Keep confirmed open work in [audit.md](audit.md) during implementation.
For clipboard, tray, hotkey, autostart or paste changes include a short Windows
smoke checklist in the handoff. Report which live checks are still unobserved.
