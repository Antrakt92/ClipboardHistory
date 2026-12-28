"""Build the small branded startup entry using Windows' existing C# compiler."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from app.config import APP_DIR, ICO_PATH


def launcher_path():
    return Path(os.environ.get("LOCALAPPDATA", APP_DIR)) / "ClipboardHistory" / "Launcher" / "ClipboardHistory.exe"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def launcher_is_current(target=None, inputs=None):
    """Check the published launcher without building or changing autostart."""
    target = Path(target) if target is not None else launcher_path()
    stamp = target.with_suffix(".json")
    try:
        if inputs is None:
            inputs = {
                "source": _sha256(Path(APP_DIR) / "app" / "assets" / "ClipboardHistoryLauncher.cs"),
                "icon": _sha256(ICO_PATH),
            }
        saved = json.loads(stamp.read_text(encoding="utf-8"))
        return saved == dict(inputs, executable=_sha256(target))
    except (OSError, ValueError, TypeError):
        return False


def ensure_launcher():
    """Publish only a complete build; compilation failure preserves the old entry."""
    source = Path(APP_DIR) / "app" / "assets" / "ClipboardHistoryLauncher.cs"
    icon = Path(ICO_PATH)
    target = launcher_path()
    stamp = target.with_suffix(".json")
    inputs = {"source": _sha256(source), "icon": _sha256(icon)}
    if launcher_is_current(target, inputs):
        return str(target)
    windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    compilers = [windows / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe"
                 for framework in ("Framework64", "Framework")]
    compiler = next((path for path in compilers if path.is_file()), None)
    if compiler is None:
        raise OSError("Windows .NET Framework compiler is unavailable; startup entry preserved")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="build-", dir=str(target.parent)) as directory:
        output = Path(directory) / target.name
        result = subprocess.run(
            [str(compiler), "/nologo", "/target:winexe", "/optimize+",
             "/reference:System.Windows.Forms.dll", "/win32icon:" + str(icon),
             "/out:" + str(output), str(source)],
            check=False, capture_output=True, text=True, errors="replace", timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode or not output.is_file():
            raise OSError("ClipboardHistory launcher build failed: " + (result.stdout + result.stderr).strip())
        metadata = Path(directory) / stamp.name
        metadata.write_text(json.dumps(dict(inputs, executable=_sha256(output))), encoding="utf-8")
        # Windows can lock either file independently. Publish the executable
        # last so a failed stamp update never changes what runs at sign-in.
        previous = Path(directory) / "previous.json"
        try:
            shutil.copyfile(stamp, previous)
        except FileNotFoundError:
            previous = None
        os.replace(metadata, stamp)
        try:
            os.replace(output, target)
        except OSError:
            if previous is None:
                stamp.unlink(missing_ok=True)
            else:
                os.replace(previous, stamp)
            raise
    return str(target)
