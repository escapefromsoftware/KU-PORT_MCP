"""Offline tests for reusing the Ku-LMS session and pages so that fewer logins and requests are sent
(no personal data, no browser, no network).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from kuport import handbook, lms, portal as portal_mod
from kuport.lms import BASE, COURSE_PATH, MATERIAL_PATH, SESSION_KEEP_SECONDS, Lms
from kuport.portal import Portal, PortalError

A, B = "SRY0000000000001", "SRY0000000000002"
DATES = {q: {"start": s, "end": e} for q, s, e in (
    (1, "2026-04-07", "2026-06-04"), (2, "2026-06-08", "2026-09-02"),
    (3, "2026-09-07", "2026-11-03"), (4, "2026-11-05", "2027-03-01"))}


def course_html(*mids):
    rows = "".join(
        f'<tr><td class="kyozaititleCell" id="{m}"><i title="資料"></i>'
        f"<a onclick=\"kyozaiTitleLink('{m}','01')\">資料</a></td><td>-</td><td>未参照</td></tr>" for m in mids)
    return ('<table class="lms-corscoll-table"><tr class="accordionHeader"><td>第1回</td><td>-</td><td>-</td><td>-</td></tr>'
            f'<tr class="kyozaiHidden"><td><table>{rows}</table></td></tr></table>')


MATERIAL_HTML = '<form id="srcl_form"></form>'


def course(cid, name=None, term="4Q", day="月"):
    return {"course_id": cid, "name": name or f"講義{cid}", "term": term, "day": day, "period": "2限", "teacher": "先生"}


class FakeResponse:
    def __init__(self, url, body="", status=200):
        self.url, self.body, self.status = url, body, status

    async def text(self):
        return self.body


class FakeHttp:
    """APIRequestContext の代わり。送ったものを記録し、同時に送られた数の最大も数える。"""

    def __init__(self, pages=None, expired=False):
        self.pages, self.expired = pages or {}, expired
        self.sent, self.active, self.max_active = [], 0, 0
        self.cookies = [{"name": "JSESSIONID", "value": "updated"}]

    async def _reply(self, url, form=None):
        path, sid = url.replace(BASE, "").split(";SID=")
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        self.sent.append((path, (form or {}).get("kougiId") or (form or {}).get("kyozaiId"), sid))
        if self.expired:
            return FakeResponse(f"{BASE}/lms/error/notLogin", status=401)
        body = self.pages.get(path, "")
        return FakeResponse(url, body(form) if callable(body) else body)

    async def get(self, url, **kwargs):
        return await self._reply(url)

    async def post(self, url, form=None, **kwargs):
        return await self._reply(url, form)

    async def storage_state(self):
        return {"cookies": self.cookies}


class FakePortal:
    """ブラウザの起動・終了だけをまねる。started は起動した回数。"""

    def __init__(self, browser_http, plain_http):
        self.browser_http, self.plain_http = browser_http, plain_http
        self.before_close, self._page, self._started_at = [], None, 0.0
        self.started, self.http_args = 0, []

    async def _run(self, op):
        return await op()

    async def _start(self):
        if self._page is None:
            self.started += 1
            self._started_at += 1
            context = SimpleNamespace(request=self.browser_http, cookies=AsyncMock(return_value=[
                {"name": "JSESSIONID", "value": "v", "domain": lms.HOST, "path": "/lms", "partitionKey": "x"}]))
            self._page = SimpleNamespace(context=context, url=f"{BASE}/lms/homeHoml/;SID=new",
                                         is_closed=lambda: False, evaluate=AsyncMock(return_value="UA"))
        return self._page

    async def http_context(self, cookies, user_agent):
        self.http_args.append((cookies, user_agent))
        return self.plain_http

    async def close(self):
        for hook in self.before_close:
            await hook()
        self._page = None


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = [1_000_000.0]  # PC の起動から長くたった時計(0 からの経過と取り違えると古いと判定される)
        for p in (patch.object(lms, "STATE_PATH", Path(tmp.name) / "state.json"),
                  patch.object(lms, "_monotonic", side_effect=lambda: self.now[0]),
                  patch.object(lms, "now_jst", return_value=datetime(2026, 12, 7, 9)),
                  patch.object(handbook, "quarter_dates", AsyncMock(return_value=DATES)),
                  patch.dict("os.environ", {"KULMS_ASSIGNMENTS_CACHE_SECONDS": "60", "KULMS_SESSION_KEEP_SECONDS": ""})):
            p.start()
            self.addCleanup(p.stop)

    def make(self, pages=None, expired=False):
        pages = {"/x": "ok", COURSE_PATH: lambda form: course_html(A, B), MATERIAL_PATH: MATERIAL_HTML, **(pages or {})}
        self.browser, self.plain = FakeHttp(pages), FakeHttp(pages, expired)
        self.portal = FakePortal(self.browser, self.plain)
        lm = Lms(self.portal)

        async def login():
            page = await self.portal._start()
            lm._set_sid("new")
            return page
        lm._sso_login = AsyncMock(side_effect=login)
        return lm


class KeptSessionTest(Base):
    async def test_after_browser_closed_no_browser_and_no_login(self):
        lm = self.make()
        await lm._request("GET", "/x")
        await self.portal.close()
        self.assertEqual((await lm._request("GET", "/x"))[0], "ok")
        self.assertEqual((self.portal.started, lm._sso_login.await_count), (1, 1))
        self.assertEqual(self.plain.sent, [("/x", None, "new")])
        cookies, ua = self.portal.http_args[0]
        self.assertEqual((ua, cookies), ("UA", [{"name": "JSESSIONID", "value": "v", "domain": lms.HOST, "path": "/lms"}]))

    async def test_closed_right_after_login_is_still_kept(self):
        # 講義一覧をログイン直後の画面から読むと、直接のリクエストを1つも送らないままブラウザが閉じることがある
        lm = self.make()
        await lm._sso_login()
        await self.portal.close()
        await lm._request("GET", "/x")
        self.assertEqual((lm._sso_login.await_count, len(self.plain.sent)), (1, 1))

    async def test_second_close_keeps_latest_cookies(self):
        lm = self.make()
        await lm._request("GET", "/x")
        for _ in range(2):
            await self.portal.close()
            await lm._request("GET", "/x")
        self.assertEqual(self.portal.http_args[1][0], self.plain.cookies)
        self.assertEqual(lm._sso_login.await_count, 1)

    async def test_expired_session_logs_in_once(self):
        lm = self.make(expired=True)
        await lm._request("GET", "/x")
        await self.portal.close()
        self.assertEqual((await lm._request("GET", "/x"))[0], "ok")
        self.assertEqual((len(self.plain.sent), lm._sso_login.await_count), (1, 2))
        self.assertIsNone(lm._kept)

    async def test_expired_between_pair_restarts_from_first(self):
        lm = self.make()
        await lm._request("GET", "/x")
        await self.portal.close()
        reply = self.plain._reply

        async def expire_on_second(url, form=None):
            self.plain.expired = bool(self.plain.sent)
            return await reply(url, form)
        self.plain._reply = expire_on_second
        await lm._request_pair(("GET", "/x", None), ("POST", "/x", {}))
        self.assertEqual((len(self.plain.sent), len(self.browser.sent)), (2, 3))

    async def test_too_old_or_disabled_session_is_not_used(self):
        lm = self.make()
        await lm._request("GET", "/x")
        await self.portal.close()
        self.now[0] += SESSION_KEEP_SECONDS + 1
        await lm._request("GET", "/x")
        self.assertEqual((self.plain.sent, lm._sso_login.await_count), ([], 2))
        with patch.dict("os.environ", {"KULMS_SESSION_KEEP_SECONDS": "0"}):
            await self.portal.close()
            await lm._request("GET", "/x")
        self.assertEqual((self.plain.sent, lm._sso_login.await_count), ([], 3))

    async def test_empty_course_list_from_kept_session_is_checked_after_login(self):
        lm = self.make({"/lms/homeHoml/doIndex": "<html></html>"})
        await lm._request("GET", "/x")
        await self.portal.close()
        self.portal._content = AsyncMock(return_value="<html></html>")
        with patch.object(lms, "parse_courses", side_effect=[[], [course("K1")]]):
            async def login():
                page = await self.portal._start()
                page.wait_for_selector = AsyncMock()
                lm._set_sid("new")
                return page
            lm._sso_login = AsyncMock(side_effect=login)
            self.assertEqual([c["course_id"] for c in await lm._fetch_courses()], ["K1"])
        lm._sso_login.assert_awaited_once()


class ConsecutiveMaterialTest(Base):
    def paths(self):
        return [p for p, _, _ in self.browser.sent]

    async def open(self, lm, mid, cid="K1"):
        return await lm._material_http(course(cid), mid, rf"kyozaiTitleLink\(\s*'{mid}'\s*,\s*'(\d+)'")

    async def test_same_course_is_opened_once(self):
        lm = self.make()
        await self.open(lm, A)
        self.assertEqual(await self.open(lm, B), (MATERIAL_HTML, "01"))
        self.assertEqual(self.paths(), [COURSE_PATH, MATERIAL_PATH, MATERIAL_PATH])

    async def test_other_course_other_screen_or_time_reopens(self):
        lm = self.make()
        await self.open(lm, A)
        await self.open(lm, A, "K2")
        self.assertEqual(self.paths().count(COURSE_PATH), 2)
        await lm._request("GET", "/x")
        await self.open(lm, A, "K2")
        self.assertEqual(self.paths().count(COURSE_PATH), 3)
        self.now[0] += 61
        await self.open(lm, A, "K2")
        self.assertEqual(self.paths().count(COURSE_PATH), 4)

    async def test_missing_material_is_rechecked_on_fresh_page(self):
        lm = self.make()
        self.browser.pages[COURSE_PATH] = course_html(A)
        await self.open(lm, A)
        self.browser.pages[COURSE_PATH] = course_html(A, B)  # 控えの後に公開された
        self.assertIsNotNone(await self.open(lm, B))
        self.assertIsNone(await self.open(lm, "SRY0000000000009"))

    async def test_unreadable_page_after_reuse_reopens_course(self):
        lm = self.make()
        await self.open(lm, A)
        replies = iter(["<html>別の画面</html>", MATERIAL_HTML])
        self.browser.pages[MATERIAL_PATH] = lambda form: next(replies)
        self.assertEqual(await self.open(lm, B), (MATERIAL_HTML, "01"))
        self.assertEqual(self.paths()[2:], [MATERIAL_PATH, COURSE_PATH, MATERIAL_PATH])
        self.browser.pages[MATERIAL_PATH] = "<html>別の画面</html>"
        with self.assertRaises(PortalError):  # いつまでもやり直さない
            await self.open(lm, A)


class FewerCoursePagesTest(Base):
    COURSES = [course("K1"), course("S1", "学習支援センター(数学)", "その他", "その他"), course("K2")]

    def make(self, *args, **kwargs):
        lm = super().make(*args, **kwargs)
        lm._fetch_courses = AsyncMock(return_value=self.COURSES)
        return lm

    def opened(self):
        return [cid for p, cid, _ in self.browser.sent if p == COURSE_PATH]

    async def test_learning_support_is_opened_only_when_asked(self):
        lm = self.make()
        await lm.assignments()
        self.assertEqual(self.opened(), ["K1", "K2"])
        self.assertFalse(lm.assignments_info["learning_support_checked"])
        await lm.assignments(include_learning_support=True)  # 除いた控えは使わず、足りない1件だけを開く
        self.assertEqual(self.opened(), ["K1", "K2", "S1"])
        self.assertTrue(lm.assignments_info["learning_support_checked"])
        await lm.assignments()
        self.assertTrue(lm.assignments_info["cached"])

    async def test_changes_after_assignments_reuse_pages_until_expiry(self):
        lm = self.make()
        await lm.assignments()
        pages = await lm.course_pages(date(2026, 12, 7))
        self.assertEqual([i["course_id"] for i, _ in pages], ["K1", "K2"])
        self.assertEqual(len(self.opened()), 2)
        self.now[0] += 61
        await lm.course_pages(date(2026, 12, 7))
        self.assertEqual(len(self.opened()), 4)

    async def test_reused_pages_do_not_extend_assignment_cache(self):
        lm = self.make()
        await lm.course_pages(date(2026, 12, 7))
        self.now[0] += 40
        await lm.assignments()
        self.assertEqual(len(self.opened()), 2)
        self.now[0] += 25  # 画面を取ってから65秒
        await lm.assignments()
        self.assertEqual(len(self.opened()), 4)

    async def test_opening_material_drops_that_page_only(self):
        lm = self.make()
        await lm.assignments()
        await lm._material_http(course("K1"), A, rf"kyozaiTitleLink\(\s*'{A}'\s*,\s*'(\d+)'")
        before = len(self.opened())
        await lm.course_pages(date(2026, 12, 7))
        self.assertEqual(self.opened()[before:], ["K1"])

    async def test_requests_are_never_sent_in_parallel(self):
        # 負荷をかけないためと、Ku-LMS が「いま開いている講義」をセッションに1つしか持たない(並列だと別の講義が返る)ため
        lm = self.make()
        await lm.assignments(include_learning_support=True)
        self.assertEqual((len(self.opened()), self.browser.max_active), (3, 1))


class PortalHttpOnlyTest(unittest.IsolatedAsyncioTestCase):
    async def test_idle_closes_http_but_release_request_does_not(self):
        with patch.object(portal_mod, "load_dotenv"):
            p = Portal()
        p._http_open, p.idle_seconds, p._last_used = True, 60.0, asyncio.get_running_loop().time()
        p._release_requested = lambda: True
        self.assertFalse(p._should_close())  # プロファイルを使っていないので、手放すものがない
        p._last_used -= 61
        self.assertTrue(p._should_close())
        p.before_close.append(AsyncMock(side_effect=RuntimeError("控えられない")))
        await p.close()  # 控えに失敗しても閉じる
        self.assertFalse(p._http_open or p._should_close())
        p._ctx, p._last_used = object(), asyncio.get_running_loop().time()
        self.assertTrue(p._should_close())


if __name__ == "__main__":
    unittest.main()
