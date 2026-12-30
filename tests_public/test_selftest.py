"""Offline tests for the run_tests tool: the bundled tests run in a separate process without credentials or network,
and the live check only reads, one page at a time (synthetic data, no browser, no network).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mcp.server.mcpserver.exceptions import ToolError

import server
from kuport import selftest
from kuport.portal import LoginRequired, PortalError
from kuport.selftest import LIVE_INTERVAL_S, LiveTester

SAMPLE = '''
import os, socket, sys, unittest

class Sample(unittest.TestCase):
    def test_pass(self):
        """成功する"""

    def test_broken(self):
        self.assertEqual("期待した値", "違う値")

    def test_environment(self):
        secrets = [n for n in ("PORTAL_URL", "KUPORT_ID", "KUPORT_PASSWORD", "KUPORT_TOTP_SECRET") if os.environ.get(n)]
        self.assertEqual(secrets, [])
        from kuport.portal import PROFILE_DIR, Portal
        self.assertEqual((Portal().user_id, Portal().password, Portal().url), ("", "", ""))
        self.assertIn("kuport-selftest-", str(PROFILE_DIR))

    def test_network(self):
        for connect in (lambda: socket.getaddrinfo("example.com", 443), lambda: socket.create_connection(("192.0.2.1", 80), 1)):
            with self.assertRaisesRegex(OSError, "外部"):
                connect()

    def test_stdin_is_closed(self):
        self.assertEqual(sys.stdin.read(), "")
'''


class OfflineTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        (self.dir / "test_sample.py").write_text(SAMPLE, encoding="utf-8")
        # このテスト自体が run_tests から動かされているときも、サンプルを動かせるようにする
        env = patch.dict("os.environ", {"KUPORT_ID": "demo", "KUPORT_PASSWORD": "secret", "PORTAL_URL": "https://portal.example"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(selftest.RUNNING_ENV, None)

    async def test_failures_are_reported_and_the_child_is_isolated(self):
        result = await selftest.run_offline(tests_dir=self.dir)
        self.assertEqual((result["ok"], result["ran"], result["failed"]), (False, 5, 1), result)
        self.assertTrue(result["failures"][0]["test"].endswith("Sample.test_broken"))
        self.assertIn("期待した値", result["failures"][0]["trace"])

    async def test_keyword_selects_tests(self):
        result = await selftest.run_offline("pass", tests_dir=self.dir)
        self.assertEqual((result["ok"], result["ran"]), (True, 1))
        nothing = await selftest.run_offline("ありえない名前", tests_dir=self.dir)
        self.assertFalse(nothing["ok"])
        self.assertIn("ありえない名前", nothing["message"])

    async def test_a_test_file_that_cannot_be_imported_is_a_failure(self):
        (self.dir / "test_sample.py").write_text("import no_such_module_here\n", encoding="utf-8")
        result = await selftest.run_offline(tests_dir=self.dir)
        self.assertFalse(result["ok"])
        self.assertIn("no_such_module_here", result["failures"][0]["trace"])

    async def test_a_hanging_test_is_stopped(self):
        (self.dir / "test_sample.py").write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        with self.assertRaisesRegex(PortalError, "止めました"):
            await selftest.run_offline(tests_dir=self.dir, timeout_s=2)

    async def test_tests_do_not_start_tests(self):
        with patch.dict("os.environ", {selftest.RUNNING_ENV: "1"}), self.assertRaisesRegex(PortalError, "テストの中から"):
            await selftest.run_offline(tests_dir=self.dir)


class LiveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000.0
        self.active = self.peak = 0
        self.calls = []

    def check(self, name, outcome="1 件"):
        async def run():
            self.calls.append(name)
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return run

    def make(self, **checks):
        return LiveTester({name: self.check(name, outcome) for name, outcome in checks.items()}, clock=lambda: self.now)

    async def test_areas_are_opened_one_at_a_time_and_a_failure_does_not_stop_the_rest(self):
        result = await self.make(a="1 件", b=PortalError("読めない"), c="3 件").run(["a", "b", "b", "c"])
        self.assertEqual((self.calls, self.peak), (["a", "b", "c"], 1))
        self.assertEqual({k: v["status"] for k, v in result["areas"].items()}, {"a": "ok", "b": "failed", "c": "ok"})
        self.assertIn("読めない", result["areas"]["b"]["detail"])
        self.assertFalse(result["ok"])

    async def test_the_same_area_is_not_opened_again_for_a_while(self):
        tester = self.make(a="1 件", b=PortalError("読めない"))
        await tester.run(["a", "b"])
        self.now += LIVE_INTERVAL_S - 1
        again = await tester.run(["a", "b"])
        self.assertEqual(self.calls, ["a", "b"])
        self.assertEqual((again["areas"]["a"]["status"], again["areas"]["b"]["status"]), ("ok", "failed"))
        self.assertIn("note", again)
        self.now += 2
        await tester.run(["a"])
        self.assertEqual(self.calls, ["a", "b", "a"])

    async def test_login_is_tried_once_and_can_be_checked_again_right_after(self):
        tester = self.make(a=LoginRequired("次の手順でログイン"), b="1 件")
        result = await tester.run(["a", "b"])
        self.assertEqual(self.calls, ["a"])
        self.assertEqual({k: v["status"] for k, v in result["areas"].items()}, {"a": "login_required", "b": "not_run"})
        self.assertEqual(result["login_required"], "次の手順でログイン")
        await tester.run(["a"])
        self.assertEqual(self.calls, ["a", "a"])


class ToolTest(unittest.IsolatedAsyncioTestCase):
    def fresh(self):
        return patch.object(server, "live_tester", LiveTester(server.live_tester.checks))

    async def test_live_reads_counts_only_and_leaves_mail_and_print_alone(self):
        timetable = '<fieldset><legend>2030年度 4Q</legend><table class="classTable"></table></fieldset>'
        with self.fresh(), patch.object(server.portal, "timetable", AsyncMock(return_value=timetable)), \
                patch.object(server.lms, "courses", AsyncMock(return_value=[{"name": "秘密の講義"}])), \
                patch.object(server.yoyaku, "bus_bookings", AsyncMock(return_value=[{"reservation_number": "1204-abcd"}])), \
                patch.object(server.library, "usage", AsyncMock(return_value={"loans": ["秘密の本"]})), \
                patch.object(server.webprint, "status", AsyncMock()) as webprint, \
                patch.object(server.mail, "list", AsyncMock()) as mail:
            result = await server.run_tests("live")
        self.assertTrue(result["ok"], result)
        self.assertEqual(list(result["areas"]), ["portal", "lms", "reservations", "library"])
        text = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("秘密", text)
        self.assertNotIn("1204-abcd", text)
        webprint.assert_not_awaited()
        mail.assert_not_awaited()

    async def test_an_unreadable_page_is_a_failure(self):
        with self.fresh(), patch.object(server.portal, "timetable", AsyncMock(return_value="<html></html>")), \
                patch.object(server.lms, "courses", AsyncMock(return_value=[])):
            result = await server.run_tests("live", ["portal", "lms"])
        self.assertEqual([r["status"] for r in result["areas"].values()], ["failed", "failed"])

    async def test_code_changed_after_start_is_reported(self):
        done = AsyncMock(return_value={"ok": True, "ran": 1})
        with patch.object(selftest, "run_offline", done):
            self.assertNotIn("restart_needed", await server.run_tests())
            with patch.dict(selftest._LOADED, {"kuport/lms.py": "古いハッシュ"}):
                self.assertEqual((await server.run_tests())["restart_needed"], ["kuport/lms.py"])

    async def test_wrong_arguments_and_overlapping_runs_are_refused(self):
        with self.assertRaises(ToolError):
            await server.run_tests("offline", ["lms"])
        with self.assertRaises(ToolError):
            await server.run_tests("live", keyword="x")
        async with server._test_lock:
            with self.assertRaisesRegex(ToolError, "実行中"):
                await server.run_tests()


if __name__ == "__main__":
    unittest.main()
