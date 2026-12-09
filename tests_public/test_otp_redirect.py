"""OTP 経由の自動転送と、本当に入力が必要な場合を区別する回帰テスト。"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from kuport.mail import Mail
from kuport.portal import LoginRequired, Portal


class Locator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector

    async def count(self):
        return int("otp" in self.selector and self.page.controls)

    async def inner_text(self):
        return ""


class Page:
    def __init__(self, *, controls=False):
        self.url = "https://slink.secioss.com/pub/otplogin.cgi"
        self.controls = controls

    def locator(self, selector, **kwargs):
        return Locator(self, selector)

    async def goto(self, url, **kwargs):
        if url == "about:blank":
            self.url = url


def portal_for(page):
    portal = Portal.__new__(Portal)
    portal.user_id, portal.password = "demo", "demo"
    portal._started_at = 1.0
    portal._is_portal = AsyncMock(side_effect=lambda p: "ku-port.example" in p.url)
    portal._start = AsyncMock(return_value=page)
    portal._goto_top = AsyncMock()
    return portal


async def redirect(page, destination):
    await asyncio.sleep(0.01)
    page.url, page.controls = destination, False


class OtpRedirectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.grace = patch("kuport.portal.OTP_TRANSITION_GRACE_S", 0.05)
        self.grace.start()
        self.addCleanup(self.grace.stop)

    async def test_portal_transient_otp_url_completes_without_manual_login(self):
        page = Page()
        task = asyncio.create_task(redirect(page, "https://ku-port.example/top"))
        await portal_for(page)._login(page)
        await task

    async def test_visible_controls_that_auto_redirect_do_not_require_manual_login(self):
        page = Page(controls=True)
        task = asyncio.create_task(redirect(page, "https://ku-port.example/top"))
        await portal_for(page)._login(page)
        await task

    async def test_real_otp_challenge_still_requires_manual_login(self):
        page = Page(controls=True)
        with self.assertRaisesRegex(LoginRequired, "ワンタイムパスワード"):
            await portal_for(page)._login(page)

    async def test_otp_controls_are_detected_without_otp_url(self):
        page = Page(controls=True)
        page.url = "https://slink.secioss.com/pub/login.cgi"
        with self.assertRaises(LoginRequired):
            await portal_for(page)._login(page)

    async def test_ordinary_page_does_not_wait_for_otp_grace(self):
        page = Page()
        page.url = "https://slink.secioss.com/pub/login.cgi"
        with patch("kuport.portal.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertFalse(await portal_for(page)._otp_required(page))
        sleep.assert_not_awaited()

    async def test_navigation_error_does_not_become_manual_otp_error(self):
        page = Page()
        page.url = "https://slink.secioss.com/pub/login.cgi"
        locator = Locator(page, "otp")
        locator.count = AsyncMock(side_effect=[RuntimeError("navigating"), 0])
        page.locator = lambda *args, **kwargs: locator
        self.assertFalse(await portal_for(page)._otp_required(page))

    async def test_mail_transient_otp_url_completes_without_manual_login(self):
        page = Page()
        portal = portal_for(page)
        task = asyncio.create_task(redirect(page, "https://mail.ns.kogakuin.ac.jp/am_bin/ammain/top?id=demo"))
        self.assertEqual(await Mail(portal)._login("教育用"), "demo")
        portal._goto_top.assert_not_awaited()
        await task

    async def test_mail_real_otp_challenge_still_requires_manual_login(self):
        with self.assertRaises(LoginRequired):
            await Mail(portal_for(Page(controls=True)))._login("教育用")


if __name__ == "__main__":
    unittest.main()
