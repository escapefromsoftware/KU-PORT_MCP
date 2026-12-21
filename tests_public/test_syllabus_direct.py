"""Tests for KLPF-style direct JSF partial AJAX syllabus fetching."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

from kuport import parsers
from kuport.portal import (
    LOGGED_OUT_TEXT,
    Portal,
    SessionLost,
    _extract_timetable_state,
    _merge_partial_fields,
    _parse_partial_updates,
    _wrap_syllabus_panel,
)

TIMETABLE_HTML = """
<form id="funcForm" action="/uprx/up/km/kmd008/Kmd00801.xhtml">
  <input type="hidden" name="funcForm" value="funcForm" />
  <input type="hidden" name="javax.faces.ViewState" value="VS1" />
  <input type="hidden" name="rx-token" value="TOK1" />
  <input type="text" name="disabledField" value="skip" disabled />
  <div class="jugyo-info">
    <div>A1234567</div>
    <button id="funcForm:btn1" title="シラバス照会画面を表示します。"></button>
  </div>
  <div class="jugyo-info">
    <div>B7654321</div>
    <button id="funcForm:btn2" title="シラバス照会画面を表示します。"></button>
  </div>
</form>
"""

def make_partial_xml(title: str, vs: str, token: str) -> str:
    return (
        '<partial-response id="j_id1"><changes>'
        f'<update id="headerForm:j_id16"><![CDATA[<input type="hidden" name="rx-token" value="{token}" />]]></update>'
        '<update id="pkx02301:dialogPanel"><![CDATA['
        f'<div class="rowStyle"><div class="ui-widget-header">科目名</div><div>{title}</div></div>'
        ']]></update>'
        f'<update id="j_id1:javax.faces.ViewState:0"><![CDATA[{vs}]]></update>'
        '</changes></partial-response>'
    )


class FakeResponse:
    def __init__(self, text: str, status: int = 200) -> None:
        self._text = text
        self.status = status

    async def text(self) -> str:
        return self._text


class FakeRequestContext:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    async def post(self, url: str, *, data: str = "", headers: dict | None = None, timeout: int = 0) -> FakeResponse:
        self.calls.append((url, {"data": data, "headers": headers or {}}))
        return self.responses.pop(0)


class FakePage:
    def __init__(self, req: FakeRequestContext, url: str = "https://ku-port.sc.kogakuin.ac.jp/uprx/up/km/kmd008/Kmd00801.xhtml") -> None:
        self.url = url
        self.context = type("Ctx", (), {"request": req})()


class SyllabusDirectHelperTests(unittest.TestCase):
    def test_extract_merge_and_parse(self) -> None:
        state = _extract_timetable_state(TIMETABLE_HTML, "https://ku-port.sc.kogakuin.ac.jp/uprx/up/bs/bsa001/Bsa00101.xhtml")
        self.assertIsNotNone(state)
        self.assertEqual(state["action"], "https://ku-port.sc.kogakuin.ac.jp/uprx/up/km/kmd008/Kmd00801.xhtml")
        self.assertEqual(state["buttons"], {"A1234567": "funcForm:btn1", "B7654321": "funcForm:btn2"})
        names = [k for k, _ in state["fields"]]
        self.assertNotIn("disabledField", names)

        updates = _parse_partial_updates(make_partial_xml("線形代数", "VS2", "TOK2"))
        merged = dict(_merge_partial_fields(state["fields"], updates))
        self.assertEqual(merged["javax.faces.ViewState"], "VS2")
        self.assertEqual(merged["rx-token"], "TOK2")

        panel = next(c for uid, c in updates if uid == "pkx02301:dialogPanel")
        parsed = parsers.parse_syllabus(_wrap_syllabus_panel(panel))
        self.assertEqual(parsed, {"title": "線形代数", "fields": {"科目名": "線形代数"}})


class SyllabusDirectPortalTests(unittest.IsolatedAsyncioTestCase):
    def make_portal(self, req: FakeRequestContext) -> Portal:
        portal = Portal.__new__(Portal)
        portal._started_at = 10.0
        portal._last_used = 0.0
        portal._timetable_state = None
        portal._lock = __import__("asyncio").Lock()
        page = FakePage(req)
        portal._start = AsyncMock(return_value=page)
        portal._open_menu = AsyncMock()
        portal._open_dialog = AsyncMock()
        portal._is_portal = AsyncMock(return_value=False)
        portal._has_screen = AsyncMock(return_value=False)
        portal._logged_out = AsyncMock(return_value=False)
        portal._remember_timetable_state(TIMETABLE_HTML, page.url)
        return portal

    async def test_consecutive_direct_posts_update_viewstate_and_token(self) -> None:
        req = FakeRequestContext([
            FakeResponse(make_partial_xml("講義1", "VS2", "TOK2")),
            FakeResponse(make_partial_xml("講義2", "VS3", "TOK3")),
        ])
        portal = self.make_portal(req)
        html1 = await portal.syllabus("A1234567")
        html2 = await portal.syllabus("B7654321")
        self.assertEqual(parsers.parse_syllabus(html1)["title"], "講義1")
        self.assertEqual(parsers.parse_syllabus(html2)["title"], "講義2")
        portal._open_menu.assert_not_awaited()
        portal._open_dialog.assert_not_awaited()
        self.assertEqual(len(req.calls), 2)
        first_body = parse_qs(req.calls[0][1]["data"])
        second_body = parse_qs(req.calls[1][1]["data"])
        self.assertEqual(first_body["javax.faces.ViewState"], ["VS1"])
        self.assertEqual(first_body["rx-token"], ["TOK1"])
        self.assertEqual(second_body["javax.faces.ViewState"], ["VS2"])
        self.assertEqual(second_body["rx-token"], ["TOK2"])

    async def test_direct_post_failure_falls_back_to_menu(self) -> None:
        req = FakeRequestContext([FakeResponse("error", status=500)])
        portal = self.make_portal(req)
        page = FakePage(req)
        portal._open_menu = AsyncMock(return_value=page)
        portal._content = AsyncMock(return_value="<html><body>no cells</body></html>")

        class EmptyLocator:
            async def count(self) -> int:
                return 0

            def filter(self, **_kw):
                return self

        page.locator = lambda _sel: EmptyLocator()
        portal._syllabus_search_page = AsyncMock(return_value=page)
        with self.assertRaisesRegex(Exception, "シラバスが見つかりません"):
            await portal.syllabus("A1234567")
        portal._open_menu.assert_awaited_once_with("学生時間割表", "Kmd008")
        self.assertIsNone(portal._timetable_state)

    async def test_logged_out_xml_raises_session_lost(self) -> None:
        req = FakeRequestContext([FakeResponse(f"<partial-response>{LOGGED_OUT_TEXT}</partial-response>")])
        portal = self.make_portal(req)
        with self.assertRaises(SessionLost):
            await portal.syllabus("A1234567")
        self.assertIsNone(portal._timetable_state)


if __name__ == "__main__":
    unittest.main()
