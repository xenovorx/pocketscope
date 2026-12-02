"""The release zip must match the Decky CLI layout and carry the phone app."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("package", ROOT / "scripts" / "package.py")
package = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(package)  # type: ignore[union-attr]


@unittest.skipUnless((ROOT / "dist" / "index.js").is_file(), "run `pnpm run build` first")
class TestReleaseZip(unittest.TestCase):
    def test_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = package.build(ROOT, Path(tmp))
            first = zip_path.read_bytes()
            zip_path.unlink()
            again = package.build(ROOT, Path(tmp))
            self.assertEqual(first, again.read_bytes(), "zip is not reproducible")
            with zipfile.ZipFile(again) as zf:
                names = {n for n in zf.namelist() if not n.endswith("/")}
        prefix = "PocketScope/"
        self.assertTrue(all(n.startswith(prefix) for n in names))
        rel = {n[len(prefix):] for n in names}
        for required in ("dist/index.js", "main.py", "plugin.json", "package.json", "LICENSE", "README.md",
                         "THIRD_PARTY_NOTICES.md", "pwa/index.html", "pwa/app.js", "pwa/style.css",
                         "py_modules/pocketscope/server.py", "py_modules/pocketscope/uinput_hid.py"):
            self.assertIn(required, rel)
        for path in rel:
            self.assertFalse(path.startswith(("src/", "tests/", "scripts/", "assets/", "defaults/", "node_modules/")), path)
            self.assertNotIn("__pycache__", path)
            self.assertFalse(path.endswith(".pyc"), path)


class TestBinPermissions(unittest.TestCase):
    def test_bin_files_are_executable_in_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            for rel in ("main.py", "LICENSE", "dist/index.js", "defaults/pwa/index.html", "defaults/pwa/app.js",
                        "bin/aria2c"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("x")
            (root / "plugin.json").write_text('{"name": "PocketScope"}')
            (root / "package.json").write_text('{"version": "9.9.9"}')
            zip_path = package.build(root, Path(tmp) / "out")
            with zipfile.ZipFile(zip_path) as zf:
                modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in zf.infolist()}
        self.assertEqual(modes["PocketScope/bin/aria2c"], 0o755)
        self.assertEqual(modes["PocketScope/main.py"], 0o644)


if __name__ == "__main__":
    unittest.main()
