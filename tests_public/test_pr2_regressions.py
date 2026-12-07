"""Offline regressions using synthetic pages and XML, without personal fixtures.

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from kuport.lms import BASE, Lms
from kuport.mail import Mail
from kuport.portal import LoginRequired, Portal, PortalError


HOME_HTML = """
<div class="lms-daybox">月曜日
  <div class="lms-card">
    <div class="courseCardInfo"><span class="term">後期</span>1</div>
    <div class="lms-cardname">Demo</div>
    <div class="lms-carduser">Teacher</div>
    <a onclick="formSubmit('KOG123')">Open</a>
  </div>
</div>
"""


class FakeNavigation:
    def __init__(self, page, url):
        self.page = page
        self.url = url

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        if exc_type is None and not self.url.search(self.page.url):
            raise TimeoutError("The server redirected the course request to login")


class FakeLmsPage:
    def __init__(self, expired=False):
        self.url = f"{BASE}/lms/homeHoml/;SID=old"
        self.html = HOME_HTML
        self.expired = expired
        self.visits = []

    def is_closed(self):
        return False

    async def goto(self, url, **kwargs):
        self.visits.append(url)
        if self.expired:
            self.url = f"{BASE}/lms/lginLgir/"
            self.html = "<h1>Login</h1>"
        else:
            self.url = url
            self.html = HOME_HTML

    async def content(self):
        return self.html

    async def wait_for_selector(self, *args, **kwargs):
        pass

    def expect_navigation(self, *, url, **kwargs):
        return FakeNavigation(self, url)

    async def evaluate(self, script):
        if not re.fullmatch(r"formSubmit\('KOG123'\)", script):
            raise AssertionError(f"Unexpected navigation: {script}")
        if self.expired:
            self.url = f"{BASE}/lms/lginLgir/"
            self.html = "<h1>Login</h1>"
        else:
            self.url = f"{BASE}/lms/homeHoml/LinkKougi;SID=new"
            self.html = "<h1>Demo course</h1>"


class FakePortal(Portal):
    def __init__(self, page):
        # Avoid reading .env or starting a real browser.
        self._page = page
        self._started_at = 1.0
        self._lock = asyncio.Lock()

    async def _start(self):
        return self._page

    async def close(self):
        pass


class LmsSessionTests(unittest.IsolatedAsyncioTestCase):
    def make_lms(self, expired=False):
        page = FakeLmsPage(expired)
        lms = Lms(FakePortal(page))
        lms._set_sid("old")

        async def login():
            page.expired = False
            page.url = f"{BASE}/lms/homeHoml/;SID=new"
            page.html = HOME_HTML
            lms._set_sid("new")
            return page

        lms._sso_login = AsyncMock(side_effect=login)
        return lms, page

    async def test_expired_session_recovers_before_opening_course(self):
        lms, page = self.make_lms(expired=True)
        _, html, info = await lms.portal._run(lambda: lms._open_course("KOG123"))
        self.assertEqual(info["course_id"], "KOG123")
        self.assertIn("Demo course", html)
        self.assertEqual(lms._cached_sid(), "new")
        lms._sso_login.assert_awaited_once()

    async def test_valid_session_refreshes_home_without_sso(self):
        lms, page = self.make_lms()
        page.html = "<h1>Old home snapshot</h1>"
        _, html, info = await lms._open_course("KOG123")
        self.assertEqual(info["course_id"], "KOG123")
        self.assertIn("Demo course", html)
        self.assertEqual(page.visits, [f"{BASE}/lms/homeHoml/;SID=old"])
        lms._sso_login.assert_not_awaited()

    async def test_expired_session_from_another_site_recovers(self):
        lms, page = self.make_lms(expired=True)
        page.url = "about:blank"
        result = await lms._logged_in_page()
        self.assertIs(result, page)
        self.assertEqual(lms._cached_sid(), "new")
        lms._sso_login.assert_awaited_once()

    async def test_manual_login_requirement_is_propagated(self):
        lms, page = self.make_lms(expired=True)
        lms._sso_login.side_effect = LoginRequired("Manual login needed")
        with self.assertRaises(LoginRequired):
            await lms._logged_in_page()
        self.assertIsNone(lms._cached_sid())
        lms._sso_login.assert_awaited_once()


def folder_xml(*items):
    return "<folder>" + "".join(
        f'<item text="{name}" realname="{name}">'
        f'<userdata name="HASH">{folder_id}</userdata></item>'
        for name, folder_id in items
    ) + "</folder>"


class MailFolderTests(unittest.IsolatedAsyncioTestCase):
    def make_mail(self, *responses):
        mail = Mail(SimpleNamespace(_started_at=1.0))
        mail._sessions["教育用"] = ("same-session", 1.0)
        mail._call = AsyncMock(side_effect=responses)
        return mail

    async def test_recreated_folder_name_resolves_to_new_id(self):
        mail = self.make_mail(
            folder_xml(("Projects", "F1")),
            folder_xml(("Archive", "F1"), ("Projects", "F2")),
        )
        self.assertEqual((await mail._folder("教育用", "Projects"))["folder_id"], "F1")
        self.assertEqual((await mail._folder("教育用", "Projects"))["folder_id"], "F2")

    async def test_renamed_folder_no_longer_matches_old_name(self):
        mail = self.make_mail(
            folder_xml(("Projects", "F1")),
            folder_xml(("Archive", "F1")),
        )
        await mail._folder("教育用", "Projects")
        with self.assertRaisesRegex(PortalError, "Projects"):
            await mail._folder("教育用", "Projects")


if __name__ == "__main__":
    unittest.main()
