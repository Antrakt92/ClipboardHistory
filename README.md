<p align="center"><img src="app/assets/icon.png" alt="Clipboard History icon" width="96" height="96"></p>

<h1 align="center">Clipboard History</h1>

<p align="center">Search, pin and paste copied text and images on Windows.</p>

<p align="center">
  <a href="#installation">Install from source</a>
  · <a href="docs/REFERENCE.md">Usage and privacy reference</a>
  · <a href="https://github.com/Antrakt92/ClipboardHistory/issues">Report a problem</a>
</p>

Clipboard History runs in the system tray. Press **Ctrl+Shift+V** to open your
history, search for an entry and select it to paste into the previous window.

**Requires Python. There is no standalone Windows installer.**
Follow [Installation](#installation) to run the source on your computer.

## Features

- Capture copied text and images, with an image preview on hover.
- Search stored text with case-insensitive Unicode matching.
- Pin entries, delete individual rows or clear unpinned history.
- Pause recording from the tray menu and optionally start with Windows.
- Use Up/Down, Enter and Escape to navigate the popup.
- Keep up to 500 unpinned entries; the default expiry is 30 days.

RLE-compressed clipboard bitmaps are skipped to avoid excessive memory use.

Copied files are stored as **FILE PATHS (text)**. Pasting those entries inserts
the paths as text; it does not restore a file-copy operation. Text entries retain
up to 50,000 characters and label longer copies with the stored-prefix length.

## Installation

Use **Windows 10 or 11** with **64-bit Python 3.11 or newer** and Tcl/Tk.
Current source requires [Pillow 13 or newer](https://pypi.org/project/pillow/13.0.0/).
The Windows test matrix covers Python 3.11 and 3.14.

In PowerShell, clone the repository and create a virtual environment:

```powershell
git clone https://github.com/Antrakt92/ClipboardHistory.git
cd ClipboardHistory
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\pythonw.exe main.pyw
```

To update an existing checkout, choose **Quit** in the tray before updating
the source and packages. Check `.\.venv\Scripts\python.exe --version`. If it is
older than 3.11, create a fresh environment with a supported interpreter.
Run the last three commands above after updating. If the interpreter path
changed, re-enable **Start with Windows** from the new environment if needed.

## Controls

| Action | Control |
|---|---|
| Open history | Ctrl+Shift+V |
| Paste an entry | Click it or select it and press Enter |
| Search | Type in the search field |
| Keep an entry | Pin it |
| Remove one entry | Its Del action; Delete in the search field edits the query |
| Stop recording temporarily | Tray → Pause recording |
| Clear regular history | History window → Clear unpinned |
| Clear all history, including pins | History window → Delete all |

Confirm either clear action by pressing the same button again within two
seconds. The search filter never limits which rows are deleted.

Automatic paste stops if the target loses focus, shortcut keys remain held,
or the app cannot verify the clipboard. If a notice reports changed or
unverified contents, check what is on the clipboard before pasting manually.

## Privacy and storage

History is stored locally at `%APPDATA%\ClipboardHistory\clipboard_history.db`.
**Pause recording** lasts until you resume or quit. Recording starts enabled
on the next launch. The app honors Windows clipboard-history opt-out markers
when supplied by the source application.

Unpinned retention can be set from 1 to 365 days, and exact executable names can
be excluded through `privacy.json`. Pins remain until removed. Process exclusions
cannot identify every source inside a browser or helper process.

Deleting history is not secure erasure of SQLite free pages, migration copies
or old disk bytes. Read the [privacy and storage reference](docs/REFERENCE.md)
for configuration, migration behavior and the optional offline compaction tool.

## Help and development

Report bugs in [GitHub Issues](https://github.com/Antrakt92/ClipboardHistory/issues)
with reproduction steps, Windows/Python versions and the expected result. Use
synthetic examples; do not attach your clipboard database, private images or
unredacted logs.

[CONTRIBUTING.md](CONTRIBUTING.md) covers source layout and local checks.
[CHANGELOG.md](CHANGELOG.md) records release history.
