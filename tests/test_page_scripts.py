"""Встроенные скрипты страниц стенда и проекта разбираются: одна синтаксическая ошибка выключает вкладку целиком."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RE_SCRIPT = re.compile(r"<script(?![^>]*\b(?:src|type)=)[^>]*>(.*?)</script>", re.S)  # данные JSON не код


@unittest.skipUnless(shutil.which("node"), "нужен Node.js: им проверяется синтаксис скриптов")
class PageScripts(unittest.TestCase):
    def test_every_inline_script_of_stand_and_project_pages_parses(self):
        pages = sorted(ROOT.glob("src/svod/*.html")) + [
            ROOT / "docs" / "index.html",
            ROOT / "docs" / "deck" / "index.html",
            ROOT / "docs" / "video" / "index.html",
        ]
        checked = 0
        for page in pages:
            for i, code in enumerate(RE_SCRIPT.findall(page.read_text("utf-8"))):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                    f.write(code)
                try:
                    r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True, timeout=60)
                finally:
                    os.unlink(f.name)
                self.assertEqual(r.returncode, 0, f"{page.relative_to(ROOT)}, скрипт {i}: {r.stderr[-300:]}")
                checked += 1
        self.assertGreater(checked, 5)


if __name__ == "__main__":
    unittest.main()
