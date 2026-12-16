"""Offline tests for Windows/Linux differences (no browser, no network).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock, Mock, patch

from kuport import portal
from kuport.portal import Portal, PortalError, fit_name, launch_problem, manual_login_instructions


class InstructionsTest(unittest.TestCase):
    def test_shell_commands_are_quoted(self):
        text = manual_login_instructions(PurePosixPath("/home/a b/it's"), PurePosixPath("/home/a b/profile"), windows=False)
        lines = text.splitlines()[-4:]
        self.assertEqual(shlex.split(lines[0]), ["cd", "/home/a b/it's"])
        self.assertEqual(shlex.split(lines[1]), ["export", "KUPORT_PROFILE_DIR=/home/a b/profile"])
        self.assertEqual(shlex.split(lines[3]), [sys.executable, "capture.py"])
        self.assertNotIn("PowerShell", text)

    def test_powershell_uses_the_running_python(self):
        """.venv を使っていなくても、Playwright が入っている Python を案内する。"""
        with patch.object(sys, "executable", r"C:\It's here\python.exe"):
            text = manual_login_instructions(windows=True)
        self.assertEqual(text.splitlines()[-1], r"& 'C:\It''s here\python.exe' capture.py")

    def test_default_browser_depends_on_platform(self):
        # ほかのライブラリは本当の OS のまま読み込み、その後で OS を変える。.env の設定に左右されないよう、その読み込みは止める
        code = ("import sys, dotenv, playwright.async_api, mcp.server.mcpserver; dotenv.load_dotenv = lambda *a, **k: None; "
                "sys.platform = sys.argv[1]; from kuport import portal as p; print(p.BROWSER_CHANNEL, p.PROFILE_DIR.name)")
        env = {**os.environ, "KUPORT_PROFILE_DIR": "", "KUPORT_BROWSER": ""}
        for platform, expected in (("linux", "chromium profile-chromium"), ("win32", "msedge profile"), ("darwin", "msedge profile")):
            with self.subTest(platform=platform):
                out = subprocess.run([sys.executable, "-c", code, platform], env=env, cwd=Path(portal.ROOT),
                                     capture_output=True, text=True, timeout=60)
                self.assertEqual(out.stdout.strip(), expected, out.stderr)


class LaunchTest(unittest.TestCase):
    def test_missing_browser_is_explained_at_once(self):
        error = Exception("BrowserType.launch_persistent_context: Executable doesn't exist at /home/u/.cache/ms-playwright/chrome")
        p = Portal()
        p._pw = Mock()
        p._pw.chromium.launch_persistent_context = AsyncMock(side_effect=error)
        with patch.object(portal.asyncio, "sleep", AsyncMock()) as sleep, self.assertRaisesRegex(PortalError, "playwright install"):
            asyncio.run(p._launch())
        sleep.assert_not_awaited()

    def test_problem_kinds(self):
        self.assertIn("install --with-deps", launch_problem("Host system is missing dependencies to run browsers.", windows=False))
        self.assertNotIn("--with-deps", launch_problem("Chromium distribution 'msedge' is not found at C:\\x", windows=True))
        self.assertIn("画面", launch_problem("headed browser without having a XServer running", windows=False))
        self.assertIsNone(launch_problem("Target page, context or browser has been closed"))  # プロファイルの取り合いは待って直る


class FileNameTest(unittest.TestCase):
    def test_long_japanese_names_fit_on_linux(self):
        name = "資料" * 60 + ".pdf"
        with patch.object(portal.os, "name", "posix"):
            short = fit_name(name)
            self.assertEqual(fit_name("短い.pdf"), "短い.pdf")
            self.assertLessEqual(len(fit_name("第1回. " + "あ" * 100).encode("utf-8")), 200)  # 拡張子ではない点
        self.assertLessEqual(len(short.encode("utf-8")), 200)
        self.assertTrue(short.startswith("資料") and short.endswith(".pdf"))
        with patch.object(portal.os, "name", "nt"):
            self.assertEqual(fit_name(name), name)


if __name__ == "__main__":
    unittest.main()
