"""Offline tests that go through the real MCP protocol: a client connects, lists the tools and calls them
(synthetic data, no personal data, no browser, no network).

Run: python -m unittest discover -s tests_public -v
"""

import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

from mcp import Client, StdioServerParameters

import server
from kuport import selftest
from kuport.portal import LoginRequired

TIMETABLE = """<fieldset><legend>2030年度 後期(4Q)</legend><table class="classTable">
<tr><th></th><th>月</th><th>火</th></tr>
<tr><th>1</th><td><div class="jugyo-info"><div class="fontB">架空の授業</div><div>架空 教員</div>
<div>A0000001</div><div><span>1-101</span><span>八王子</span></div></div></td><td></td></tr></table></fieldset>"""
BOOKING = {"date": "2030-12-02", "direction": "八王子→新宿", "departure_time": "10:00"}


def text_of(result) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


class InMemoryTest(unittest.IsolatedAsyncioTestCase):
    """同じプロセスの中でつなぎ、ポータルの部分だけを偽物にする。"""

    def setUp(self):
        for store in (server._pending, server._committed):
            store.clear()
            self.addCleanup(store.clear)

    async def test_tools_that_commit_something_are_marked_and_explained(self):
        async with Client(server.mcp) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
        two_step = {name for name, t in tools.items() if "confirm_token" in t.input_schema["properties"]}
        self.assertEqual(two_step, {
            "book_shuttle_bus", "cancel_shuttle_bus_booking", "book_learning_support", "cancel_learning_support_booking",
            "request_library_hold", "request_library_external", "submit_webprint", "cancel_webprint_job",
            "submit_course_evaluation", "submit_lms_report", "start_lms_quiz", "submit_lms_quiz"})
        for name in two_step:
            with self.subTest(tool=name):
                self.assertFalse(tools[name].annotations.read_only_hint)
                self.assertNotIn("confirm_token", tools[name].input_schema.get("required", []))
                self.assertIn("2段階", tools[name].description)
        self.assertTrue(tools["run_tests"].annotations.read_only_hint)
        self.assertEqual([n for n, t in tools.items() if not (t.description or "").strip()], [])

    async def test_a_read_tool_returns_parsed_data(self):
        with patch.object(server.portal, "timetable", AsyncMock(return_value=TIMETABLE)):
            async with Client(server.mcp) as client:
                result = await client.call_tool("get_timetable", {"day": "月"})
        self.assertFalse(result.is_error)
        data = result.structured_content
        self.assertEqual(data["term"], "2030年度 後期(4Q)")
        self.assertEqual([(c["name"], c["room"], c["code"]) for c in data["classes"]], [("架空の授業", "1-101", "A0000001")])

    async def test_login_instructions_reach_the_client(self):
        with patch.object(server.portal, "timetable", AsyncMock(side_effect=LoginRequired("次の4行を貼り付けてください"))):
            async with Client(server.mcp) as client:
                result = await client.call_tool("get_timetable", {})
        self.assertTrue(result.is_error)
        self.assertIn("次の4行を貼り付けてください", text_of(result))

    async def test_a_booking_is_sent_once_and_only_with_the_token(self):
        # 確認で決まった便(_pinned)は、利用者には見せず、確定のときにそのまま渡す
        book = AsyncMock(side_effect=lambda *a, commit, expected=None: {
            "status": "booked" if commit else "preview", **({} if commit else {"_pinned": {"service": ["便", "乗り場"]}})})
        with patch.object(server.yoyaku, "bus_book", book):
            async with Client(server.mcp) as client:
                preview = (await client.call_tool("book_shuttle_bus", BOOKING)).structured_content
                wrong = await client.call_tool("book_shuttle_bus", {**BOOKING, "confirm_token": "ffffffff"})
                other = await client.call_tool(
                    "book_shuttle_bus", {**BOOKING, "departure_time": "11:00", "confirm_token": preview["confirm_token"]})
                self.assertEqual([c.kwargs["commit"] for c in book.await_args_list], [False])
                done = await client.call_tool("book_shuttle_bus", {**BOOKING, "confirm_token": preview["confirm_token"]})
                again = await client.call_tool("book_shuttle_bus", {**BOOKING, "confirm_token": preview["confirm_token"]})
        self.assertEqual(preview["status"], "preview")
        self.assertNotIn("_pinned", preview)
        self.assertEqual(book.await_args.kwargs["expected"], {"service": ["便", "乗り場"]})
        self.assertTrue(wrong.is_error and other.is_error and again.is_error)
        self.assertEqual(done.structured_content["status"], "booked")
        self.assertEqual([c.kwargs["commit"] for c in book.await_args_list], [False, True])

    async def test_unknown_values_are_refused_before_the_portal_is_used(self):
        services = AsyncMock()
        with patch.object(server.yoyaku, "bus_services", services):
            async with Client(server.mcp) as client:
                result = await client.call_tool("get_shuttle_bus", {"date": "2030-12-02", "direction": "新宿→東京"})
        self.assertTrue(result.is_error)
        services.assert_not_awaited()


class StdioTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_real_server_process_starts_and_answers(self):
        """クライアントが使うのと同じ起動方法(python server.py)で立ち上げ、つながることを確かめる。"""
        env = {**os.environ, **dict.fromkeys(selftest.SECRET_ENV, "")}  # .env のログイン情報を読ませない
        params = StdioServerParameters(command=sys.executable, args=[str(selftest.ROOT / "server.py")],
                                       cwd=str(selftest.ROOT), env=env)
        async with Client(params, read_timeout_seconds=60) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            # ブラウザを使わずに答えられる呼び出し(PORTAL_URL がないので、開こうとしてもここで止まる)
            result = await client.call_tool("get_timetable", {})
        self.assertIn("run_tests", names)
        self.assertEqual(names, {t.name for t in await server.mcp.list_tools()})
        self.assertTrue(result.is_error)
        self.assertIn("PORTAL_URL", text_of(result))


if __name__ == "__main__":
    unittest.main()
