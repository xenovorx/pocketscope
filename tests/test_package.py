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


if __name__ == "__main__":
    unittest.main()
