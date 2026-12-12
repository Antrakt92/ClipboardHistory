"""Exercise the actual Windows installation in addition to the grammar floor."""
import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MINIMUM = (3, 11)


class PythonCompatibilityTests(unittest.TestCase):
    def test_application_and_tools_parse_with_minimum_python(self):
        paths = [ROOT / "main.pyw"]
        for directory in ("app", "tools"):
            paths.extend(sorted((ROOT / directory).rglob("*.py")))
        for path in paths:
            with self.subTest(path=str(path.relative_to(ROOT))):
                ast.parse(path.read_text(encoding="utf-8"), feature_version=MINIMUM)

    def test_reject_syntax_newer_than_minimum(self):
        with self.assertRaises(SyntaxError):
            ast.parse("type Entry = str", feature_version=MINIMUM)

    def test_windows_dependencies_load_without_starting_the_app(self):
        self.assertGreaterEqual(sys.version_info[:2], MINIMUM)
        import tkinter

        import customtkinter
        import pystray
        import win32clipboard
        from PIL import Image, features

        self.assertTrue(callable(customtkinter.CTk))
        self.assertTrue(callable(pystray.Icon))
        self.assertTrue(callable(tkinter.Tk))
        self.assertTrue(callable(win32clipboard.OpenClipboard))
        self.assertGreaterEqual(int(Image.__version__.split(".")[0]), 13)
        self.assertTrue(features.check("zlib"), "PNG support requires zlib")


if __name__ == "__main__":
    unittest.main()
