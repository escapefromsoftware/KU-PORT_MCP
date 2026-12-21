"""Offline regressions for the follow-up fixes to PR #2 (no personal data, no browser).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from kuport import library as lib
from kuport.lms import BASE, Lms
from kuport.portal import LoginRequired, Portal, PortalError


class FakeLocator:
    def filter(self, **kwargs):
        return self

    @property
    def first(self):
        return self

    async def count(self):
        return 1

    async def dispatch_event(self, *args):
        pass


class FakeResponseWait:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePortalPage:
    url = "https://ku-port.example/portal"

    def locator(self, *args, **kwargs):
        return FakeLocator()

    def expect_response(self, *args, **kwargs):
        return FakeResponseWait()

    def is_closed(self):
        return False


class FakePortal(Portal):
    def __init__(self, page):
        # .env を読まず、ブラウザも起動しない
        self._page = page
        self._started_at = 1.0
        self._lock = asyncio.Lock()

    async def _start(self):
        return self._page

    async def close(self):
        pass


class OpenMenuTests(unittest.IsolatedAsyncioTestCase):
    def make_portal(self, current_code):
        page = FakePortalPage()
        portal = FakePortal(page)
        portal._goto_top = AsyncMock(return_value=page)
        portal._has_screen = AsyncMock(side_effect=lambda _page, code: code == current_code)
        portal._wait_ajax_idle = AsyncMock()
        portal._wait_screen = AsyncMock(return_value="<html>[Kmd008]</html>")
        return portal

    async def test_same_screen_goes_to_top_before_menu(self):
        # 同じ画面(前の検索条件が残っている)から同じメニューを開くときは、ロゴでトップに戻ってから押す
        portal = self.make_portal("Kmd008")
        screens = iter([True, False])  # 最初は同じ画面、ロゴで戻ったあとは別の画面
        portal._has_screen = AsyncMock(side_effect=lambda _page, code: next(screens))
        await portal._open_menu("学生時間割表", "Kmd008")
        self.assertEqual(portal._goto_top.await_args_list, [call(for_menu=True), call()])

    async def test_same_screen_reopens_top_when_logo_did_not_leave(self):
        # ロゴで戻っても同じ画面のままなら、古い画面を読まないようトップを開き直す
        portal = self.make_portal("Kmd008")
        await portal._open_menu("学生時間割表", "Kmd008")
        self.assertEqual(portal._goto_top.await_args_list,
                         [call(for_menu=True), call(), call(for_menu=True, force=True)])

    async def test_other_screen_uses_menu_directly(self):
        portal = self.make_portal("Bsd007")
        await portal._open_menu("学生時間割表", "Kmd008")
        self.assertEqual(portal._goto_top.await_args_list, [call(for_menu=True)])


class FakeOpacPage:
    url = f"https://{lib.OPAC_HOST}/opac/askmenu.do"

    def locator(self, *args, **kwargs):
        return FakeLocator()


class LibraryUsageTests(unittest.IsolatedAsyncioTestCase):
    def make_library(self, *nav_results, reusable=True):
        library = lib.Library(FakePortal(FakeOpacPage()))
        library._looks_logged_in = AsyncMock(return_value=reusable)
        library._login = AsyncMock(return_value=FakeOpacPage())
        library._nav = AsyncMock(side_effect=nav_results)
        return library

    async def test_stale_opac_page_relogs_in(self):
        # 開いたままの画面はログイン済みに見えるが、サーバー側のセッションは切れていた
        library = self.make_library("<html>ログインしてください</html>", "<html>利用状況一覧</html>")
        html = await library._usage_html()
        self.assertIn("利用状況一覧", html)
        self.assertEqual(library._login.await_args_list, [call(reuse=True), call(reuse=False)])

    async def test_live_session_reuses_page(self):
        library = self.make_library("<html>利用状況一覧</html>")
        await library._usage_html()
        self.assertEqual(library._login.await_args_list, [call(reuse=True)])

    async def test_navigation_error_on_stale_page_relogs_in(self):
        library = self.make_library(TimeoutError("navigation"), "<html>利用状況一覧</html>")
        self.assertIn("利用状況一覧", await library._usage_html())
        self.assertEqual(library._login.await_count, 2)

    async def test_no_open_page_logs_in_once(self):
        # 開いたままの画面がなければ、はじめからログインを確かめるので、失敗してもやり直さない
        library = self.make_library("<html>エラー</html>", reusable=False)
        with self.assertRaises(lib.PortalError):
            await library._usage_html()
        self.assertEqual(library._login.await_args_list, [call(reuse=False)])


class FakeResponse:
    def __init__(self, url, status=200, body="ok"):
        self.url, self.status, self.body = url, status, body

    async def text(self):
        return self.body


class FakeLmsRequest:
    """page.context.request の代わり。送った (method, path, SID) を記録し、決めた順に応答を返す。"""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)  # True: 正常 / False: ログイン画面に飛ばされる
        self.sent = []

    def _reply(self, method, url):
        path, sid = url.split(";SID=")
        self.sent.append((method, path.replace(BASE, ""), sid))
        if self.outcomes.pop(0):
            return FakeResponse(url, body=f"{method} {path.replace(BASE, '')} {sid}")
        return FakeResponse(f"{BASE}/lms/lginLgir/")

    async def get(self, url, **kwargs):
        return self._reply("GET", url)

    async def post(self, url, **kwargs):
        return self._reply("POST", url)


class LmsRequestPairTests(unittest.IsolatedAsyncioTestCase):
    def make_lms(self, outcomes):
        request = FakeLmsRequest(outcomes)
        page = SimpleNamespace(context=SimpleNamespace(request=request), url=f"{BASE}/lms/homeHoml/;SID=new")
        lms = Lms(FakePortal(page))
        lms._set_sid("old")

        async def login():
            lms._set_sid("new")
            return page

        lms._sso_login = AsyncMock(side_effect=login)
        return lms, request

    async def test_expired_before_second_step_restarts_pair(self):
        # 1回目のあとでセッションが切れたら、2回目だけを新しいセッションで送らず、1回目からやり直す
        lms, request = self.make_lms([True, False, True, True])
        first, second = await lms._request_pair(("GET", "/a", None), ("POST", "/b", {}))
        self.assertEqual(request.sent, [("GET", "/a", "old"), ("POST", "/b", "old"),
                                        ("GET", "/a", "new"), ("POST", "/b", "new")])
        self.assertEqual((first, second), ("GET /a new", "POST /b new"))
        lms._sso_login.assert_awaited_once()

    async def test_expired_before_first_step_relogs_in_once(self):
        lms, request = self.make_lms([False, True, True])
        await lms._request_pair(("GET", "/a", None), ("POST", "/b", {}))
        self.assertEqual(request.sent, [("GET", "/a", "old"), ("GET", "/a", "new"), ("POST", "/b", "new")])
        lms._sso_login.assert_awaited_once()

    async def test_stable_session_sends_pair_once(self):
        lms, request = self.make_lms([True, True])
        await lms._request_pair(("GET", "/a", None), ("POST", "/b", {}))
        self.assertEqual(len(request.sent), 2)
        lms._sso_login.assert_not_awaited()

    async def test_second_step_failing_twice_gives_up(self):
        lms, request = self.make_lms([True, False, True, False])
        with self.assertRaises(PortalError):
            await lms._request_pair(("GET", "/a", None), ("POST", "/b", {}))
        self.assertEqual(len(request.sent), 4)


class IcalCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        lib._ICAL_CACHE.clear()

    def tearDown(self):
        lib._ICAL_CACHE.clear()

    async def test_error_page_is_not_cached(self):
        with patch.object(lib, "_http_get", AsyncMock(side_effect=["<html>error</html>", "BEGIN:VCALENDAR\nEND:VCALENDAR"])):
            self.assertIn("error", await lib._get_ical("cal"))
            self.assertNotIn("cal", lib._ICAL_CACHE)
            self.assertIn("VCALENDAR", await lib._get_ical("cal"))
            self.assertIn("cal", lib._ICAL_CACHE)
            self.assertIn("VCALENDAR", await lib._get_ical("cal"))  # 2回目はキャッシュから
            self.assertEqual(lib._http_get.await_count, 2)


class DailyBriefTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_tasks_are_cancelled_and_collected(self):
        import server

        started, cancelled = [], []

        async def slow(*args):
            started.append(args)
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.append(args)
                raise

        async def timetable_needs_login():
            await asyncio.sleep(0.01)  # 裏のタスクが動き出してから失敗させる
            raise LoginRequired("login")

        with patch.object(server.lib, "library_calendar", slow), patch.object(server.lib, "_http_get", slow), \
                patch.object(server.portal, "timetable", timetable_needs_login):
            with self.assertRaises(LoginRequired):
                await server.get_daily_brief("2026-12-07")
        self.assertEqual(len(started), len(server.lib.LIBRARY_CALENDARS) + 1)
        self.assertEqual(len(cancelled), len(started))


if __name__ == "__main__":
    unittest.main()
