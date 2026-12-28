import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import win32api
import win32gui

from app import startup_launcher


class StartupLauncherTests(unittest.TestCase):
    def test_publication_failure_keeps_previous_executable_and_stamp(self):
        for locked in (".json", ".exe"):
            with self.subTest(locked=locked), tempfile.TemporaryDirectory() as directory, \
                    mock.patch.dict(os.environ, {"LOCALAPPDATA": directory}):
                target = startup_launcher.launcher_path()
                stamp = target.with_suffix(".json")
                target.parent.mkdir(parents=True)
                target.write_bytes(b"previous")
                stamp.write_bytes(b"{}")
                replace = os.replace

                def publish(source, destination, locked=locked, replace=replace):
                    if destination.suffix == locked:
                        raise PermissionError("synthetic busy file")
                    replace(source, destination)

                with mock.patch.object(startup_launcher.os, "replace", side_effect=publish), \
                        self.assertRaises(PermissionError):
                    startup_launcher.ensure_launcher()
                self.assertEqual(b"previous", target.read_bytes())
                self.assertEqual(b"{}", stamp.read_bytes())

    def test_launcher_status_rejects_missing_and_modified_binary(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "ClipboardHistory.exe"
            inputs = {"source": "source fixture", "icon": "icon fixture"}
            self.assertFalse(startup_launcher.launcher_is_current(target, inputs))
            target.write_bytes(b"synthetic launcher")
            target.with_suffix(".json").write_text(
                json.dumps(dict(inputs, executable=startup_launcher._sha256(target))),
                encoding="utf-8",
            )
            self.assertTrue(startup_launcher.launcher_is_current(target, inputs))
            target.write_bytes(b"changed")
            self.assertFalse(startup_launcher.launcher_is_current(target, inputs))

    def test_native_branding_launch_and_reuse_with_special_character_paths(self):
        with tempfile.TemporaryDirectory(prefix="Clipboard ! & O'Brien ") as directory, \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": directory}):
            launcher = startup_launcher.ensure_launcher()
            translations = win32api.GetFileVersionInfo(launcher, r"\VarFileInfo\Translation")
            language, codepage = translations[0]
            field = rf"\StringFileInfo\{language:04x}{codepage:04x}\FileDescription"
            self.assertEqual(win32api.GetFileVersionInfo(launcher, field), "ClipboardHistory")
            version = win32api.GetFileVersionInfo(launcher, "\\")
            self.assertEqual(version["FileVersionMS"], 2 << 16)
            self.assertEqual(version["FileVersionLS"], 2 << 16)
            large, small = win32gui.ExtractIconEx(launcher, 0, 1)
            self.assertTrue(large and small)
            for handle in large + small:
                win32gui.DestroyIcon(handle)
            script = Path(directory) / "проверка & !.py"
            output = Path(directory) / "result.json"
            script.write_text("import json,os,pathlib,sys\n"
                              "pathlib.Path('result.json').write_text(json.dumps([sys.argv,os.getcwd()]))\n",
                              encoding="utf-8")
            check = subprocess.run([launcher, "--check", sys.executable, str(script)], timeout=10, check=True)
            self.assertEqual(check.returncode, 0)
            self.assertFalse(output.exists())
            result = subprocess.run([launcher, "--wait", sys.executable, str(script)], timeout=10, check=True)
            self.assertEqual(result.returncode, 0)
            argv, cwd = json.loads(output.read_text())
            self.assertEqual(argv, [str(script)])
            # A runner may use an 8.3 alias for TEMP while GetCurrentDirectory
            # returns the long path. Verify the actual directory and script.
            self.assertTrue(Path(cwd).samefile(directory), (cwd, directory))
            self.assertTrue((Path(cwd) / script.name).samefile(script))
            self.assertNotEqual(subprocess.run([launcher, "--check", sys.executable, str(script) + ".missing"],
                                              timeout=10, check=False).returncode, 0)
            with mock.patch.object(startup_launcher.subprocess, "run") as compile_again:
                self.assertEqual(startup_launcher.ensure_launcher(), launcher)
            compile_again.assert_not_called()

    def test_build_failure_never_publishes_executable(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": directory}), \
                mock.patch.object(startup_launcher.subprocess, "run", return_value=
                                  subprocess.CompletedProcess([], 1, "failed", "")):
            with self.assertRaisesRegex(OSError, "build failed"):
                startup_launcher.ensure_launcher()
            self.assertFalse(startup_launcher.launcher_path().exists())


if __name__ == "__main__":
    unittest.main()
