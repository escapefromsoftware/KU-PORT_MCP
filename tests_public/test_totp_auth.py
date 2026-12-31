"""Tests for KLPF-style RFC 6238 TOTP generation, normalization, auto-fill, and auth lockout."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from kuport.portal import LoginRequired, Portal, generate_totp, normalize_totp_secret


class FakeElement:
    def __init__(self, *, count: int = 1, checked: bool = False, text: str = "") -> None:
        self._count = count
        self._checked = checked
        self._text = text
        self.filled: list[str] = []
        self.dispatched: list[str] = []
        self.clicked = 0
        self.pressed: list[str] = []

    @property
    def first(self) -> "FakeElement":
        return self

    def nth(self, _index: int) -> "FakeElement":
        return self

    async def count(self) -> int:
        return self._count

    async def fill(self, value: str) -> None:
        self.filled.append(value)

    async def dispatch_event(self, event: str) -> None:
        self.dispatched.append(event)

    async def is_checked(self) -> bool:
        return self._checked

    async def click(self) -> None:
        self.clicked += 1
        self._checked = True

    async def press(self, key: str) -> None:
        self.pressed.append(key)

    async def inner_text(self) -> str:
        return self._text


class FakeOtpPage:
    def __init__(self, *, url: str = "https://slink.secioss.com/pub/otplogin.cgi",
                 transition_on_submit: bool = True, remember_checked: bool = False) -> None:
        self.url = url
        self.transition_on_submit = transition_on_submit
        self.otp_box = FakeElement(count=1)
        self.remember = FakeElement(count=1, checked=remember_checked)
        self.submit = FakeElement(count=1)
        self.body = FakeElement(count=1, text="")
        self.empty = FakeElement(count=0)

        orig_click = self.submit.click
        orig_press = self.otp_box.press

        async def submit_click() -> None:
            await orig_click()
            if self.transition_on_submit:
                self.url = "https://ku-port.sc.kogakuin.ac.jp/top"

        async def box_press(key: str) -> None:
            await orig_press(key)
            if self.transition_on_submit:
                self.url = "https://ku-port.sc.kogakuin.ac.jp/top"

        self.submit.click = submit_click
        self.otp_box.press = box_press

    def locator(self, selector: str) -> FakeElement:
        if "remember" in selector:
            return self.remember
        if "onetime_input" in selector or "one-time-code" in selector or "otp" in selector:
            return self.otp_box
        if "login_button" in selector:
            return self.submit
        if selector == "body":
            return self.body
        return self.empty


class TotpHelperTests(unittest.TestCase):
    RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

    def test_rfc6238_sha1_vectors(self) -> None:
        self.assertEqual(generate_totp(self.RFC_SECRET, now=59), "287082")
        self.assertEqual(generate_totp(self.RFC_SECRET, now=1111111109), "081804")
        self.assertEqual(generate_totp(self.RFC_SECRET, now=1234567890), "005924")

    def test_normalize_totp_secret(self) -> None:
        self.assertEqual(normalize_totp_secret(" jbsw-y3dp ehpk 3pxp== "), "JBSWY3DPEHPK3PXP")
        uri = "otpauth://totp/Kogakuin:student?secret=jbswy3dpehpk3pxp&issuer=Kogakuin"
        self.assertEqual(normalize_totp_secret(uri), "JBSWY3DPEHPK3PXP")
        for bad in (None, "", "SHORT", "INVALID!SECRET!1234", "otpauth://hotp/Test?secret=JBSWY3DPEHPK3PXP"):
            with self.subTest(bad=bad):
                self.assertEqual(normalize_totp_secret(bad), "")
                self.assertIsNone(generate_totp(bad or ""))


class TotpLoginAndLockoutTests(unittest.IsolatedAsyncioTestCase):
    def make_portal(self, secret: str = "JBSWY3DPEHPK3PXP") -> Portal:
        portal = Portal.__new__(Portal)
        portal.url = "https://ku-port.sc.kogakuin.ac.jp/"
        portal.user_id = "demo"
        portal.password = "demo"
        portal.totp_secret = normalize_totp_secret(secret)
        portal._auth_attempts = {}
        portal._auth_blocked_reason = None
        portal._is_portal = AsyncMock(side_effect=lambda p: "ku-port" in p.url)
        return portal

    async def test_login_autofills_totp_and_checks_remember(self) -> None:
        portal = self.make_portal()
        page = FakeOtpPage(transition_on_submit=True, remember_checked=False)
        with patch("kuport.portal.OTP_TRANSITION_GRACE_S", 0.01), \
                patch("kuport.portal.generate_totp", return_value="123456"):
            await portal._login(page)
        self.assertEqual(page.otp_box.filled, ["123456"])
        self.assertEqual(page.otp_box.dispatched, ["input", "change"])
        self.assertEqual(page.remember.clicked, 1)
        self.assertEqual(page.submit.clicked, 1)
        self.assertEqual(portal._auth_attempts, {})

    async def test_login_does_not_loop_if_otp_remains(self) -> None:
        portal = self.make_portal()
        page = FakeOtpPage(transition_on_submit=False, remember_checked=True)
        with patch("kuport.portal.OTP_TRANSITION_GRACE_S", 0.01), \
                patch("kuport.portal.generate_totp", return_value="123456"):
            with self.assertRaisesRegex(LoginRequired, "ワンタイムパスワード"):
                await portal._login(page)
        self.assertEqual(page.otp_box.filled, ["123456"])
        self.assertEqual(page.submit.clicked, 1)

    def test_auth_attempt_lockout_and_reset(self) -> None:
        portal = self.make_portal()
        for offset in (0.0, 1.0, 2.0):
            portal._claim_auth_attempt("password", now=1000.0 + offset)
        with self.assertRaisesRegex(LoginRequired, "再送上限"):
            portal._claim_auth_attempt("password", now=1003.0)
        portal.reset_auth_lock()
        # 5 attempts spaced 20s apart pass; 6th within 600s locks out
        for i in range(5):
            portal._claim_auth_attempt("otp", now=2000.0 + i * 20.0)
        with self.assertRaisesRegex(LoginRequired, "再送上限"):
            portal._claim_auth_attempt("otp", now=2100.0)
        portal.reset_auth_lock()
        portal._claim_auth_attempt("otp", now=2101.0)


if __name__ == "__main__":
    unittest.main()
