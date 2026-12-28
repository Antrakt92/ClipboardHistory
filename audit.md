# ClipboardHistory Audit

Track confirmed open work here. Completed fixes belong in Git history.

## Open findings

### CH-AUDIT-008 - Real GUI and Win32 behavior still needs manual checks

Priority: P3.

Storage, clipboard filtering, search, paste-result handling, popup positioning, autostart commands, and launcher integrity have synthetic tests. Those tests do not prove the live clipboard owner identity, pystray notifications, focus handoff, display scaling, or a real Windows sign-in.

Next steps:

- After a fresh Windows sign-in, before copying anything, paste a saved
  item into a disposable editor. Confirm that a newer copy during selection
  cancels the paste. Synthetic tests cover an empty clipboard at sequence
  zero, a failed format count, racing copies and post-write verification.
- On a disposable profile check that the tray recovers once after a backend
  failure, then stops the app if controls remain unavailable. The synthetic
  tests cover failed setup, timeout, stale callbacks and loop exit.
- On a test Windows session, check text, image, and copied-file capture; excluded and unknown-owner clipboard updates; pause recording; paste cancellation notices; and search while copies arrive.
- Check that consecutive copies still appear once each after Windows reports an already closed clipboard (error 1418). Synthetic tests cover stable, changed and unavailable sequence numbers.
- On a disposable profile, select a large test image and immediately copy new text, select another entry or quit. Check that the newest copy survives and no delayed keystroke reaches the old window.
- Check that a late second click on either clear button requires fresh confirmation. Use only a temporary history with synthetic pins.
- Check popup position and keyboard behavior at multiple display scales and work areas.
- Verify branded autostart name/icon in a freshly opened Windows Startup apps list and verify sign-in launch. The native launcher test checks metadata, icon extraction, Unicode paths, and no launch in verification mode, but does not replace logon.

### CH-AUDIT-009 - Strong deletion and source-policy limits

Priority: P3.

`privacy.json` controls unpinned retention (1–365 days) and exact executable-name exclusions. Pinned entries still persist until explicitly removed. An exclusion uses the clipboard owner process, which may differ from the original content source, especially for shared browser/helper processes. When exclusions are configured and the owner cannot be identified, capture is skipped. This behavior needs live Win32 validation.

Deleting or expiring entries reuses SQLite free pages but does not guarantee secure erasure. Legacy migration copies and quarantined databases may still hold older content. Removing automatic `VACUUM` eliminates its observed UI/database-read stall, but the file can remain at its high-water size. The [offline tool](docs/REFERENCE.md#optional-offline-compaction) previews by default. With `--yes` it replaces the closed database and keeps a backup by default.

Next steps:

- Specify whether the product needs stronger source identification or a user-facing settings UI.
- Check the [offline workflow](docs/REFERENCE.md#optional-offline-compaction) on a disposable Windows profile with a synthetic history, including reopening the compacted file in the app.

### CH-AUDIT-020 - File paths are intentionally text, pending product choice

Priority: P3.

`CF_HDROP` entries without text are stored as `file_paths` and visibly labeled `FILE PATHS (text)`. Selecting one writes the saved paths as text. This avoids implying that the app can restore a file-copy operation, but users who expect `CF_HDROP` paste into Explorer still cannot do so. Older entries remain ordinary text rows because their original clipboard format was not stored.

Next steps:

- If actual file-copy restoration is wanted, define a structured path-list format, validation, `CF_HDROP` output, and tests for moved/deleted files. File paths can expose project and document names.

## Checks for future changes

Run the [Windows checks](CONTRIBUTING.md#checks). Keep live observations
separate from synthetic and mocked test results.
