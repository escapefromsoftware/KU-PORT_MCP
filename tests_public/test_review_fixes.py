"""コードの点検で見つかった問題の回帰テスト(大学のサイトには接続しない)。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ["PORTAL_URL"] = ""

from playwright.async_api import Error as PlaywrightError  # noqa: E402

import server  # noqa: E402
from kuport import gdrive, handbook, library, webprint, yoyaku  # noqa: E402
from kuport import portal as portal_mod  # noqa: E402
from kuport import schedule as sched  # noqa: E402
from kuport.gdrive import Drive, TooLarge  # noqa: E402
from kuport.mail import Mail  # noqa: E402
from kuport.portal import LoginRequired, NotSent, Portal, PortalError  # noqa: E402

DAY = yoyaku.now_jst().date() + timedelta(days=5)
NO_SLEEP = patch.object(asyncio, "sleep", AsyncMock())


# ------------------------------------------------------------------ 確定の前と後の区別


class Recorder:
    """_run_commit に渡された progress を覚えておき、押したボタンと、そのとき「送った」ことになっていたかを記録する。"""

    def __init__(self) -> None:
        self.progress: dict = {"sent": False}
        self.clicks: list[tuple[str, bool]] = []
        self.portal = SimpleNamespace(_run=lambda op: op(), _run_commit=self.run, _settle=AsyncMock(),
                                      _content=AsyncMock(return_value="x"))

    async def run(self, op, progress):
        self.progress = progress
        return await op()

    def click(self, name: str) -> None:
        self.clicks.append((name, self.progress["sent"]))

    @property
    def final(self) -> list[str]:
        """「送った」ことにしてから押したボタン。"""
        return [name for name, sent in self.clicks if sent]


class Loc:
    def __init__(self, page: "FakePage", sel: str) -> None:
        self.page, self.sel = page, sel
        self.first = self

    def nth(self, _i): return self
    def locator(self, sel, **_): return Loc(self.page, f"{self.sel} {sel}")
    async def count(self): return next((n() if callable(n) else n for k, n in self.page.counts.items() if k in self.sel), 1)
    async def click(self): self.page.rec.click(self.sel)
    async def is_enabled(self): return True
    async def get_attribute(self, _n): return "submit('/webopac/illexe.do')"
    async def inner_text(self): return self.page.text
    async def check(self, **_): self.page.checked = True
    async def fill(self, _v): pass
    async def wait_for(self, **_): pass


class FakePage:
    def __init__(self, rec: Recorder, text: str = "", counts: dict | None = None) -> None:
        self.rec, self.text, self.counts, self.checked, self.url = rec, text, counts or {}, False, "https://example.invalid/"
        for name in ("goto", "fill", "select_option", "set_input_files", "wait_for_selector"):
            setattr(self, name, AsyncMock())
        self.evaluate = AsyncMock(return_value=[])
        self.on, self.remove_listener = MagicMock(), MagicMock()

    def locator(self, sel, has=None, **_):
        return Loc(self, has.sel if has else sel)


class SendPointTest(unittest.IsolatedAsyncioTestCase):
    """8つのツールすべてで、確定のボタンだけが「送った」ことになってから押される。"""

    async def test_shuttle_bus(self):
        rec = Recorder()
        r = yoyaku.Reservations(rec.portal)
        confirm = {"route": "八王子→新宿", "date": DAY.isoformat(), "service": "便A 10:00", "commuter_pass": None}
        services = {"services": [{"name": "便A", "stop": "乗り場", "time": "10:00", "seats": 3, "available": True, "service_id": "1"}]}

        async def nav(_page, loc):
            rec.click(loc.sel)
            return "x"

        with patch.object(r, "_bus_bookings", AsyncMock(return_value=[])), patch.object(r, "_click_nav", nav), \
                patch.object(r, "_bus_services_page", AsyncMock(return_value=(FakePage(rec), services, {}))), \
                patch.object(yoyaku, "parse_bus_confirm", lambda _h: dict(confirm)):
            seen = await r.bus_book("八王子→新宿", DAY, "10:00", False)
            self.assertEqual(rec.final, [])
            result = await r.bus_book("八王子→新宿", DAY, "10:00", True, expected=seen["_pinned"])
        self.assertEqual((result["status"], rec.final), ("sent_unverified", ["button[name='.send']"]))

        rec.clicks.clear()
        booking = {"reservation_number": "1-a", "_pk": "9", "cancelled": False, "cancelable": True, "date": None, "time": None}
        with patch.object(r, "_open", AsyncMock(return_value=FakePage(rec))), \
                patch.object(yoyaku, "parse_bus_bookings", lambda _h: [booking]), \
                patch.object(r, "_bus_bookings", AsyncMock(return_value=[])), patch.object(r, "_click_nav", nav):
            await r.bus_cancel("1-a", True)
        self.assertEqual(len(rec.clicks), 1)
        self.assertIn("delcheck", rec.final[0])

    def learning_support(self, rec, confirm, final_html="完了"):
        r = yoyaku.Reservations(rec.portal)

        async def nav(_page, loc):
            rec.click(loc.sel)
            return final_html if rec.progress["sent"] else "入力画面"

        page = (FakePage(rec), "数学", [{"name": "架空 教員", "available": True, "_pk": "7"}])
        return r, (patch.object(r, "_lsc_teacher_page", AsyncMock(return_value=page)), patch.object(r, "_click_nav", nav),
                   patch.object(yoyaku, "parse_lsc_confirm", lambda h: dict(confirm) if h == "入力画面" else None))

    CONFIRM = {"campus": "八王子", "subject": "数学", "teacher": "架空 教員", "date": DAY.isoformat(), "start": "10:00",
               "end": "10:30", "students_options": ["1名"], "method_options": ["対面"]}
    BOOK = ("数学", DAY, "10:00", "架空", "対面", "質問", 1)

    async def test_learning_support(self):
        rec = Recorder()
        r, patches = self.learning_support(rec, self.CONFIRM)
        with patches[0], patches[1], patches[2], patch.object(r, "_lsc_bookings", AsyncMock(return_value=([], ""))):
            seen = await r.lsc_book(*self.BOOK, False)
            await r.lsc_book(*self.BOOK, True, expected=seen["_pinned"])
            self.assertEqual(rec.final, ["form button.primary"])
            # 確認したときと別の教員になっていたら、押さずに中止する
            rec.clicks.clear()
            with self.assertRaisesRegex(PortalError, "確認したときと違う"):
                await r.lsc_book(*self.BOOK, True, expected={**seen["_pinned"], "teacher": "架空 別人"})
            self.assertEqual((rec.final, rec.progress["sent"]), ([], False))

        rec.clicks.clear()
        booking = {"date": DAY.isoformat(), "start": "10:00", "cancelled": False, "cancelable": True, "text": "t", "_index": 0}
        page = FakePage(rec, f"{DAY.year}年{DAY.month}月{DAY.day}日 10:00")
        with patch.object(r, "_open", AsyncMock(return_value=page)), patches[1], \
                patch.object(yoyaku, "parse_lsc_bookings", lambda _h: [booking]):
            await r.lsc_cancel(DAY, "10:00", True, expected="t")
        self.assertEqual((len(rec.clicks), len(rec.final)), (1, 1))

    async def test_learning_support_returned_to_the_form(self):
        """入力エラーで戻されたときは、照会で予約がないと確かめられた場合だけ「送っていない」とみなす。"""
        active = {"date": DAY.isoformat(), "start": "10:00", "cancelled": False}
        for after, sent in (([], False), ([active], True), (PortalError("読めない"), True)):
            with self.subTest(after=after):
                rec = Recorder()
                r, patches = self.learning_support(rec, self.CONFIRM, final_html="入力画面")
                bookings = AsyncMock(side_effect=[([], ""), after if isinstance(after, Exception) else (after, "")])
                with patches[0], patches[1], patches[2], patch.object(r, "_lsc_bookings", bookings), \
                        self.assertRaisesRegex(PortalError, "予約できませんでした"):
                    await r.lsc_book(*self.BOOK, True, expected={k: v for k, v in self.CONFIRM.items() if "options" not in k})
                self.assertEqual(rec.progress["sent"], sent)

    async def test_library(self):
        for kind in ("予約", "取り寄せ", "複写", "購入"):
            with self.subTest(kind=kind):
                rec = Recorder()
                lib = library.Library(rec.portal)
                page = FakePage(rec, counts={"[name=wk_tel_inp]:visible": 0})

                async def nav(_page, action):
                    await action()
                    return "依頼内容確認"

                detail = {"title": "架空の本", "holdings": [{"no": "0001", "_holid": "1"}]}
                with patch.object(lib, "_login", AsyncMock(return_value=page)), patch.object(lib, "_nav", nav), \
                        patch.object(lib, "_usage_html", AsyncMock(return_value="")), \
                        patch.object(library, "parse_opac_detail", lambda _h: detail), \
                        patch.object(library, "_reservation_count", MagicMock(side_effect=[1, 2])), \
                        patch.object(library, "_request_count", MagicMock(side_effect=[1, 2])):
                    page.evaluate.return_value = [] if kind == "予約" else True
                    if kind == "予約":
                        result = await lib.request_hold("BB1", "0001", "新宿", "0", "", True)
                    else:
                        result = await lib.request_external(kind, {}, "新宿", "0", "備考", False, "雑誌", True)
                self.assertEqual((result["status"], len(rec.final)), ("requested", 1))
                self.assertIn("決定", rec.final[0])
                self.assertGreater(len(rec.clicks), 1)

    async def test_webprint_cancel(self):
        rec = Recorder()
        wp = webprint.WebPrint(rec.portal)
        page = FakePage(rec, "a.pdf")
        page.counts = {":checked": lambda: int(page.checked)}
        job = {"job_id": 3, "name": "a.pdf", "created": "c", "holding": True, "status": "保留中", "cancelled": False}
        with patch.object(wp, "_login", AsyncMock(return_value=page)), NO_SLEEP, \
                patch.object(wp, "_jobs", AsyncMock(side_effect=[[job], [{**job, "cancelled": True}]])):
            result = await wp.cancel(3, True, expected={"name": "a.pdf", "created": "c"})
        self.assertEqual((result["status"], rec.final), ("cancelled", [".ui-dialog:visible button"]))


class WebPrintSendTest(unittest.IsolatedAsyncioTestCase):
    async def send(self, response=None, click_error=False, posted=False, enabled=True):
        """送信の結果(または例外)と、「送った」ことになったか。"""
        rec = Recorder()
        wp = webprint.WebPrint(rec.portal)
        page = FakePage(rec)
        page.evaluate.return_value = "ok"
        listeners = []
        page.on = lambda _name, fn: listeners.append(fn)

        async def click(loc):
            rec.click(loc.sel)
            if posted:
                listeners[0](SimpleNamespace(method="POST", url="https://print.example/WebPrint/Print"))
            if click_error:
                raise PlaywrightError("Timeout")

        class Expect:
            async def __aenter__(self):
                value = asyncio.get_running_loop().create_future()
                value.set_result(SimpleNamespace(json=AsyncMock(return_value=response)))
                return SimpleNamespace(value=value)

            async def __aexit__(self, *_):
                return False

        page.expect_response = lambda *_a, **_k: Expect()
        with tempfile.TemporaryDirectory() as tmp, NO_SLEEP, patch.object(Loc, "click", click), \
                patch.object(webprint, "page_count", lambda _p: 1), \
                patch.object(Loc, "is_enabled", AsyncMock(return_value=enabled)), \
                patch.object(wp, "_login", AsyncMock(return_value=page)), patch.object(wp, "_jobs", AsyncMock(return_value=[])), \
                patch.object(wp, "_printers", AsyncMock(return_value=[])), patch.object(wp, "_pick_printer", lambda *_: ("新宿", "1")):
            path = Path(tmp) / "a.pdf"
            path.write_bytes(b"%PDF-1")
            try:
                return await wp.submit(path, "新宿", 1, "白黒", "片面", None, True), rec
            except PortalError as e:
                return e, rec

    async def test_button_that_cannot_be_pressed(self):
        error, rec = await self.send(enabled=False)
        self.assertIsInstance(error, PortalError)
        self.assertEqual((rec.clicks, rec.progress["sent"]), ([], False))
        error, rec = await self.send(click_error=True)
        self.assertIsInstance(error, PortalError)
        self.assertFalse(rec.progress["sent"])

    async def test_click_error_after_the_file_went_out_is_not_called_unsent(self):
        result, rec = await self.send(click_error=True, posted=True)
        self.assertEqual((result["status"], rec.progress["sent"]), ("sent_unverified", True))

    async def test_refused_by_the_server(self):
        error, _ = await self.send({"Success": False, "Message": "この形式は印刷できません"})
        self.assertIsInstance(error, NotSent)
        self.assertIn("この形式は印刷できません", str(error))
        # 番号が付いていれば、受け付けられている可能性がある
        result, rec = await self.send({"Success": False, "instanceID": "9"})
        self.assertEqual((result["status"], rec.progress["sent"]), ("sent_unverified", True))


class CommitTest(unittest.IsolatedAsyncioTestCase):
    async def test_run_commit(self):
        portal = Portal.__new__(Portal)
        portal._lock, portal.close, runs = asyncio.Lock(), AsyncMock(), []

        def op(progress, sent, error):
            async def run():
                runs.append(sent)
                progress["sent"] = sent
                raise error
            return run

        for error in (PortalError("満席"), LoginRequired("要ログイン"), RuntimeError("画面が落ちた")):
            for sent in (False, True):
                with self.subTest(error=error, sent=sent), self.assertRaises(PortalError) as caught:
                    progress = {"sent": False}
                    await portal._run_commit(op(progress, sent, error), progress)
                self.assertEqual(isinstance(caught.exception, NotSent), not sent)
                self.assertIn(str(error), str(caught.exception))
        self.assertEqual(len(runs), 6)  # どちらの失敗でも自動ではやり直さない

    async def test_every_tool_can_be_confirmed_again_only_if_nothing_was_sent(self):
        day = DAY.isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "a.pdf"
            pdf.write_bytes(b"%PDF-1")
            cases = [
                (server.book_shuttle_bus, server.yoyaku, "bus_book", dict(date=day, direction="八王子→新宿", departure_time="10:00")),
                (server.cancel_shuttle_bus_booking, server.yoyaku, "bus_cancel", dict(reservation_number="1-a")),
                (server.book_learning_support, server.yoyaku, "lsc_book",
                 dict(subject="数学", date=day, start_time="10:00", teacher="x", method="対面", question="q")),
                (server.cancel_learning_support_booking, server.yoyaku, "lsc_cancel", dict(date=day, start_time="10:00")),
                (server.request_library_hold, server.library, "request_hold", dict(bibid="BB1", pickup="新宿", phone="0")),
                (server.request_library_external, server.library, "request_external",
                 dict(kind="取り寄せ", title="t", pickup="新宿", phone="0", note="領収書不要")),
                (server.submit_webprint, server.webprint, "submit", dict(file_path=str(pdf), printer="新宿")),
                (server.cancel_webprint_job, server.webprint, "cancel", dict(job_id=1)),
                (server.submit_course_evaluation, server.evaluation, "submit", dict(course_code="A0000001", answers={"1": "a"})),
                (server.submit_lms_report, server.lms, "submit_report", dict(material_id="REP1", answer="a")),
            ]
            for tool, obj, method, args in cases:
                for error, again in ((NotSent("送信前"), True), (PortalError("送信後"), False)):
                    with self.subTest(tool=tool.__name__, error=str(error)), patch.dict(server._pending, clear=True), \
                            patch.dict(server._committed, clear=True):
                        async def fake(*_a, commit=False, _error=error, **_k):
                            if commit:
                                raise _error
                            return {"status": "preview", "_pinned": None}

                        with patch.object(obj, method, fake):
                            token = (await tool(**args))["confirm_token"]
                            with self.assertRaises(type(error)):
                                await tool(**args, confirm_token=token)
                            with self.assertRaises(server.ToolError):  # 使ったトークンは、どちらの失敗でも使えない
                                await tool(**args, confirm_token=token)
                            if again:
                                self.assertIn("confirm_token", await tool(**args))
                            else:
                                with self.assertRaisesRegex(server.ToolError, "二重"):
                                    await tool(**args)


class SameTimeBusTest(unittest.IsolatedAsyncioTestCase):
    """同じ時刻に2つの便があり、確認から確定までの間に空きが入れ替わったとき。"""

    async def book(self, available, expected=None, stop="乗り場A"):
        rec = Recorder()
        r = yoyaku.Reservations(rec.portal)
        services = [{"name": f"便{n}", "stop": stop if n == "A" else "乗り場B", "time": "10:00", "seats": int(n in available),
                     "available": n in available, "service_id": n} for n in "AB"]
        chosen = {}

        async def nav(_page, loc):
            rec.click(loc.sel)
            return "x"

        real = Loc.click

        async def click(loc):
            if m := re.search(r"value='(\w)'", loc.sel):
                chosen["id"] = m[1]
            await real(loc)

        def confirm(_html):
            return {"route": "八王子→新宿", "date": DAY.isoformat(), "service": f"便{chosen['id']} 10:00", "commuter_pass": None}

        with patch.object(r, "_bus_bookings", AsyncMock(return_value=[])), patch.object(r, "_click_nav", nav), \
                patch.object(r, "_bus_services_page", AsyncMock(return_value=(FakePage(rec), {"services": services}, {}))), \
                patch.object(Loc, "click", click), patch.object(yoyaku, "parse_bus_confirm", confirm):
            return await r.bus_book("八王子→新宿", DAY, "10:00", expected is not None, expected), rec

    async def test_only_the_confirmed_service_is_booked(self):
        seen, _ = await self.book("B")
        self.assertEqual(seen["booking"]["service"], "便B 10:00")
        done, rec = await self.book("B", seen["_pinned"])
        self.assertEqual((done["status"], len(rec.final)), ("sent_unverified", 1))
        with self.assertRaisesRegex(PortalError, "満席"):
            await self.book("A", seen["_pinned"])
        # 確認の後で隣の便にも空きが出ても、確認した便を予約できる
        done, rec = await self.book("AB", seen["_pinned"])
        self.assertEqual(len(rec.final), 1)
        self.assertTrue(any("value='B'" in sel for sel, _ in rec.clicks))

    async def test_changed_service_is_refused(self):
        seen, _ = await self.book("A")
        with self.assertRaisesRegex(PortalError, "なくなった"):
            await self.book("A", seen["_pinned"], stop="別の乗り場")
        changed = {**seen["_pinned"], "confirm": {**seen["_pinned"]["confirm"], "commuter_pass": "あり"}}
        with self.assertRaisesRegex(PortalError, "確認したときと違う"):
            await self.book("A", changed)


# ------------------------------------------------------------------ シラバスの年度


def timetable_html(year: int | None) -> str:
    legend = f"<legend>{year}年度 後期(4Q)</legend>" if year else ""
    return (f'<form id="funcForm" action="/x"><fieldset>{legend}<div class="jugyo-info"><div>A1234567</div>'
            '<button id="b1" title="シラバス照会画面を表示します。"></button></div></fieldset></form>')


class SyllabusYearTest(unittest.IsolatedAsyncioTestCase):
    async def open(self, year, cached=None, shown=None):
        """(どこから開いたか, 時間割の画面を開いた回数, 検索に渡した年度)"""
        p = Portal.__new__(Portal)
        p._started_at, p._run = 0.0, lambda op: op()
        page = SimpleNamespace(url="https://portal.example/", locator=lambda _s: SimpleNamespace(filter=lambda **_k: Loc(FakePage(Recorder()), "a")))
        for name, value in (("_start", page), ("_is_portal", False), ("_open_menu", page), ("_content", timetable_html(shown)),
                            ("_syllabus_via_direct_post", "時間割"), ("_syllabus_search_page", page), ("_open_dialog", "検索")):
            setattr(p, name, AsyncMock(return_value=value))
        if cached is not None:
            p._remember_timetable_state(timetable_html(cached), page.url)
        html = await p.syllabus("A1234567", year=year)
        searched = p._syllabus_search_page.await_args
        return html, p._open_menu.await_count, searched and searched.kwargs["year"]

    async def test_year(self):
        now = portal_mod._academic_year_now()
        cases = {
            # 控えた時間割と同じ年度なら、そこから開く
            (now, now, None): ("時間割", 0, None),
            (None, now, None): ("時間割", 0, None),
            # 別の年度は、時間割を使わずにその年度で検索する
            (now - 1, now, None): ("検索", 0, now - 1),
            (now - 1, None, None): ("検索", 0, now - 1),
            # 今年度なら時間割を開いて、表示された年度を確かめる
            (now, None, now): ("時間割", 1, None),
            (now, now - 1, now): ("時間割", 1, None),
            (now, None, now - 1): ("検索", 1, now),
            (now, None, None): ("検索", 1, now),  # 年度を読み取れなければ、合っているとはみなさない
            (None, None, None): ("時間割", 1, None),
        }
        for (year, cached, shown), expected in cases.items():
            with self.subTest(year=year, cached=cached, shown=shown):
                self.assertEqual(await self.open(year, cached, shown), expected)


class Spinner:
    """PrimeFaces の Spinner。打鍵したときだけ値を覚え、欄を離れると覚えている値に書き戻す。"""

    def __init__(self, year: str = "2030", maximum: int = 2031) -> None:
        self.text = self.kept = year
        self.maximum = maximum

    async def input_value(self): return self.text
    async def fill(self, value): self.text = value
    async def dispatch_event(self, _name): pass
    async def select_text(self): self.text = ""

    async def press_sequentially(self, value):
        self.text += value
        self.kept = str(min(int(self.text), self.maximum))

    async def press(self, _key): self.blur()
    def blur(self): self.text = self.kept


class SearchYearTest(unittest.IsolatedAsyncioTestCase):
    def make(self, box: Spinner):
        """検索ボタンを押したときの年度の欄を submitted に記録する。"""
        p = Portal.__new__(Portal)
        p._run, submitted = lambda op: op(), []
        page = SimpleNamespace(url="https://portal.example/", locator=lambda _sel: box)

        async def submit(_page, _button):
            box.blur()
            submitted.append(box.text)
            return "<form></form>"

        p._open_menu, p._content = AsyncMock(return_value=page), AsyncMock(return_value="")
        p._select, p._wait_ajax_idle, p._submit = AsyncMock(), AsyncMock(), submit
        return p, submitted

    async def test_the_year_reaches_the_search(self):
        for open_screen in (lambda p, y: p.syllabus_search(year=y), lambda p, y: p.timetable(y, "後期(4Q)")):
            with NO_SLEEP:
                p, submitted = self.make(Spinner())
                await open_screen(p, 2029)
                self.assertEqual(submitted, ["2029"])
                # 画面が受け付けない年度を、別の年度の結果で答えない
                p, submitted = self.make(Spinner())
                with self.assertRaisesRegex(PortalError, "2040 にできませんでした"):
                    await open_screen(p, 2040)
                self.assertEqual(submitted, [])

    async def test_a_year_that_reverts_after_the_search_is_an_error(self):
        for open_screen in (lambda p: p.syllabus_search(year=2029), lambda p: p.timetable(2029)):
            box = Spinner()
            p, _ = self.make(box)

            async def submit(_page, _button):
                box.text = "2030"
                return ""

            p._submit = submit
            with NO_SLEEP, self.assertRaisesRegex(PortalError, "2029 にできませんでした"):
                await open_screen(p)

    async def test_a_timetable_without_classes_forgets_the_previous_form(self):
        p = Portal.__new__(Portal)
        p._remember_timetable_state(timetable_html(2030), "https://portal.example/")
        self.assertEqual(p._timetable_state[1]["year"], 2030)
        p._remember_timetable_state('<form id="funcForm"></form>', "https://portal.example/")
        self.assertIsNone(p._timetable_state)


# ------------------------------------------------------------------ 保存・一覧の取りこぼし


FOLDER_IDS = {name: f"folder-{name}-0123456789abcdef" for name in ("top", "sub", "deep")}


def folder_page(*entries: tuple[str, str, str]) -> tuple[bytes, dict, str]:
    html = "".join(f'<div class="flip-entry" id="entry-{i}"><a href="{href}"><div class="flip-entry-title">{title}</div></a></div>'
                   for i, href, title in entries)
    return f'<div class="flip-entries">{html}</div>'.encode(), {}, ""


def file_entry(n: int) -> tuple[str, str, str]:
    return f"file-{n:020d}", f"https://drive.google.com/file/d/file-{n:020d}/view", f"資料{n}.pdf"


def folder_entry(name: str) -> tuple[str, str, str]:
    return FOLDER_IDS[name], f"https://drive.google.com/drive/folders/{FOLDER_IDS[name]}", name


class DriveFolderTest(unittest.IsolatedAsyncioTestCase):
    async def save(self, pages: dict) -> list[dict]:
        drive = Drive(None)

        async def get(url):
            return next(page for name, page in pages.items() if FOLDER_IDS[name] in url)

        with patch.object(drive, "_get", get), \
                patch.object(drive, "_file", AsyncMock(side_effect=lambda _i, _d, title, **_k: {"name": title, "path": title})):
            return await drive.save(f"https://drive.google.com/drive/folders/{FOLDER_IDS['top']}", Path("資料"), "")

    async def test_files_over_the_limit_are_reported(self):
        with patch.object(gdrive, "FOLDER_MAX_FILES", 3):
            all_saved = await self.save({"top": folder_page(*map(file_entry, range(3)))})
            out = await self.save({"top": folder_page(*map(file_entry, range(5)))})
        self.assertFalse([f for f in all_saved if "error" in f])
        self.assertEqual([f["name"] for f in out if "path" in f], ["資料0.pdf", "資料1.pdf", "資料2.pdf"])
        self.assertEqual(len(out), 4)
        self.assertIn("残り 2 件", out[3]["error"])
        self.assertIn("資料3.pdf、資料4.pdf", out[3]["error"])

    async def test_folders_too_deep_are_reported(self):
        out = await self.save({"top": folder_page(folder_entry("sub")), "sub": folder_page(file_entry(1), folder_entry("deep"))})
        self.assertEqual([f["name"] for f in out], ["資料1.pdf", "deep"])
        self.assertIn(f"/drive/folders/{FOLDER_IDS['deep']}", out[1]["error"])

    async def test_too_large_export_leaves_a_shortcut(self):
        drive = Drive(None)
        doc = f"https://docs.google.com/document/d/{'d' * 25}/edit"
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(drive, "_get", AsyncMock(return_value=(b"<html>", {"content-type": "text/html"}, doc))), \
                patch.object(drive, "_doc", AsyncMock(side_effect=TooLarge("400MB"))):
            result = await drive._file("d" * 25, Path(tmp), "資料")
            self.assertTrue(result["shortcut"] and Path(result["path"]).is_file())
        self.assertIn("400MB", result["note"])


# ------------------------------------------------------------------ 授業日程表・便覧の更新

ITEM = {"section": None, "title": "2030年度授業日程表", "url": "https://www.example.invalid/cal/2030.pdf"}
WEEK = handbook.CACHE_TTL_S + 60


def quarters(first="2030-04-08"):
    return {1: {"start": first, "end": "2030-06-06"}, 2: {"start": "2030-06-10", "end": "2030-09-02"},
            3: {"start": "2030-09-09", "end": "2030-11-03"}, 4: {"start": "2030-11-07", "end": "2031-03-01"}}


class CalendarCacheTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.fetch = MagicMock(side_effect=AssertionError("取りに行ってはいけない"))
        self.listing = AsyncMock(return_value={"items": [ITEM]})
        for target, name, value in (
                (handbook, "CACHE_DIR", self.dir), (handbook, "_QUARTER_CACHE", {}), (handbook, "_REFRESH_RETRY", {}),
                (sched, "_MEMORY", {}), (handbook, "_fetch", self.fetch), (handbook, "list_handbooks", self.listing),
                (handbook, "_extract", self.extract), (handbook, "parse_quarter_dates", lambda text, _y: self.parse(text))):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.pdf = handbook.pdf_path(ITEM)
        self.text = self.pdf.with_suffix(".json")

    @staticmethod
    def extract(pdf: Path) -> list[str]:
        data = pdf.read_bytes().decode()
        if data == "壊れた PDF":
            raise ValueError(data)
        return [data]

    @staticmethod
    def parse(text: str):
        return quarters(text) if text.startswith("2030-") else None

    def answer(self, *results):
        self.fetch.side_effect = list(results)

    def age(self, *paths: Path, seconds: float = WEEK):
        for path in paths:
            os.utime(path, (time.time() - seconds,) * 2)

    def forget(self):
        """MCP サーバーを起動し直したときと同じ状態。"""
        for memory in (handbook._QUARTER_CACHE, handbook._REFRESH_RETRY, sched._MEMORY):
            memory.clear()

    async def test_pdf_is_checked_only_after_a_week(self):
        self.answer(("初版".encode(), "Mon, 01 Apr 2030 00:00:00 GMT"))
        self.assertEqual(await handbook.pages_of(ITEM), ["初版"])
        self.assertEqual(await handbook.pages_of(ITEM), ["初版"])
        self.assertEqual(self.fetch.call_count, 1)

        # 1週間後: 前回の Last-Modified を付けて聞き、変わっていなければ保存済みのものを使う(次の1週間は聞かない)
        self.age(self.text)
        self.answer((None, "Mon, 01 Apr 2030 00:00:00 GMT"))
        self.assertEqual(await handbook.pages_of(ITEM), ["初版"])
        self.assertEqual(self.fetch.call_args.args, (ITEM["url"], "Mon, 01 Apr 2030 00:00:00 GMT"))
        self.assertEqual(await handbook.pages_of(ITEM), ["初版"])
        self.assertEqual(self.fetch.call_count, 2)

        self.age(self.text)
        self.answer(("改訂版".encode(), "Tue, 02 Apr 2030 00:00:00 GMT"))
        self.assertEqual(await handbook.pages_of(ITEM), ["改訂版"])
        self.assertEqual((self.pdf.read_text("utf-8"), json.loads(self.text.read_text("utf-8"))), ("改訂版", ["改訂版"]))
        self.assertEqual(self.pdf.with_suffix(".modified").read_text(), "Tue, 02 Apr 2030 00:00:00 GMT")

    async def test_pdf_saved_by_an_older_version(self):
        """Last-Modified を控えていないときは、条件を付けずに1回だけ取り直して比べる。"""
        self.pdf.write_text("初版", encoding="utf-8")
        self.text.write_text('["初版"]', encoding="utf-8")
        self.age(self.pdf, self.text)
        self.answer(("初版".encode(), "Mon, 01 Apr 2030 00:00:00 GMT"))
        self.assertEqual(await handbook.pages_of(ITEM), ["初版"])
        self.assertEqual(self.fetch.call_args.args, (ITEM["url"], None))
        self.assertFalse(handbook.is_stale(self.text))
        self.assertTrue(self.pdf.with_suffix(".modified").exists())

    async def test_failed_check_keeps_the_saved_copy(self):
        for failure in (OSError("offline"), ("壊れた PDF".encode(), None)):
            with self.subTest(failure=failure):
                self.forget()
                self.pdf.write_text("初版", encoding="utf-8")
                self.text.write_text('["初版"]', encoding="utf-8")
                self.age(self.pdf, self.text)
                self.fetch.reset_mock()
                self.answer(failure)
                for _ in range(2):  # 続けて呼んでも、しばらくは取りに行かない
                    self.assertEqual(await handbook.pages_of(ITEM), ["初版"])
                self.assertEqual((self.fetch.call_count, self.pdf.read_text("utf-8")), (1, "初版"))
                self.assertEqual(sorted(p.suffix for p in self.dir.iterdir()), [".json", ".pdf"])

    async def test_quarter_dates_follow_a_replaced_calendar(self):
        self.answer((b"2030-04-08", None))
        self.assertEqual(await handbook.quarter_dates(2030), quarters())
        self.forget()
        self.assertEqual(await handbook.quarter_dates(2030), quarters())  # 保存したものを使う
        self.assertEqual((self.listing.await_count, self.fetch.call_count), (1, 1))

        saved = self.dir / "quarters_2030.json"
        self.forget()
        self.age(saved, self.text)
        self.answer((b"2030-04-09", None))
        for _ in range(2):
            self.assertEqual(await handbook.quarter_dates(2030), quarters("2030-04-09"))
        self.assertEqual((self.listing.await_count, self.fetch.call_count), (2, 2))

        # 大学のサイトにつながらなければ、前に読めた日付を使う(1時間は聞き直さない)
        self.forget()
        self.age(saved, self.text)
        self.listing.side_effect = PortalError("つながらない")
        for _ in range(2):
            self.assertEqual(await handbook.quarter_dates(2030), quarters("2030-04-09"))
        self.assertEqual(self.listing.await_count, 3)

        # 差し替え後の表を読めなければ、古い日付を正しいとはみなさない
        self.forget()
        self.listing.side_effect = None
        self.answer(("作りの違う表".encode(), None))
        self.assertIsNone(await handbook.quarter_dates(2030))

    async def test_long_running_server_checks_again(self):
        """サーバーを起動したままでも、覚えている日付を1週間より長くは使わない。"""
        self.answer((b"2030-04-08", None))
        await handbook.quarter_dates(2030)
        later = SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + WEEK)
        with patch.object(handbook, "time", later):
            self.age(self.dir / "quarters_2030.json", self.text)
            self.answer((b"2030-04-09", None))
            self.assertEqual(await handbook.quarter_dates(2030), quarters("2030-04-09"))

    @staticmethod
    def class_days(skip: date | None = None) -> dict[date, dict]:
        """check_class_days を通る授業日。skip の授業は、最後の授業日の次の日に振り替える。"""
        days: dict[date, dict] = {}
        for q in sched.QUARTERS:
            start = date.fromisoformat(quarters()[q]["start"])
            kinds = sorted({sched.SEMESTER[q], *([f"{q}Q"] if q in (2, 4) else [])})
            plan = {start + timedelta(n): {"kinds": kinds} for n in range(49) if (start + timedelta(n)).weekday() < 6}
            if skip in plan:
                del plan[skip]
                plan[max(plan) + timedelta(2)] = {"kinds": kinds, "as_weekday": sched.WEEKDAYS[skip.weekday()]}
            days.update(plan)
        return days

    async def test_class_days_follow_a_replaced_calendar(self):
        moved = date(2030, 4, 17)
        old, new = self.class_days(), self.class_days(skip=moved)
        self.assertTrue(sched.check_class_days(new, quarters()))
        self.answer((b"2030-04-08", None))
        with patch.object(sched, "read_page", lambda _pdf: ([], [])), patch.object(sched, "read_class_days") as read:
            read.return_value = old
            for _ in range(2):
                self.assertIn(moved, await sched.class_days(2030))
            self.forget()
            self.assertEqual(await sched.class_days(2030), old)
            self.assertEqual(read.call_count, 1)

            # クォーターの日付は同じで、振替の日だけが変わった表
            self.forget()
            self.age(*self.dir.glob("*.json"))
            self.answer((b"2030-04-08 ", None))
            read.return_value = new
            with patch.object(handbook, "parse_quarter_dates", lambda *_: quarters()):
                self.assertEqual(await sched.class_days(2030), new)

            # つながらなければ前のものを使う
            self.forget()
            self.age(*self.dir.glob("*.json"))
            self.listing.side_effect = PortalError("つながらない")
            self.assertEqual(await sched.class_days(2030), new)

            # 読めない表のときは使わず、続けて呼んでも一覧を取り直さない
            self.forget()
            self.listing.side_effect = None
            self.listing.reset_mock()
            self.answer((b"2030-04-08", None))
            read.return_value = None
            for _ in range(2):
                self.assertIsNone(await sched.class_days(2030))
            self.assertEqual(self.listing.await_count, 2)  # クォーターの日付と授業日で1回ずつ


class ConditionalFetchTest(unittest.TestCase):
    def fetch(self, answer, modified=None):
        with patch.object(handbook.urllib.request, "urlopen", MagicMock(side_effect=[answer])) as opened:
            return handbook._fetch("https://x.example/a.pdf", modified), opened.call_args.args[0]

    def test_not_modified(self):
        error = urllib.error.HTTPError("https://x.example/a.pdf", 304, "Not Modified", {}, None)
        result, request = self.fetch(error, "Mon, 01 Apr 2030 00:00:00 GMT")
        self.assertEqual(result, (None, "Mon, 01 Apr 2030 00:00:00 GMT"))
        self.assertEqual(request.get_header("If-modified-since"), "Mon, 01 Apr 2030 00:00:00 GMT")

    def test_new_content(self):
        response = MagicMock(headers={"Last-Modified": "Tue, 02 Apr 2030 00:00:00 GMT"})
        response.__enter__.return_value = response
        response.read.return_value = b"%PDF-"
        result, request = self.fetch(response)
        self.assertEqual(result, (b"%PDF-", "Tue, 02 Apr 2030 00:00:00 GMT"))
        self.assertFalse(request.has_header("If-modified-since"))


# ------------------------------------------------------------------ Webプリントのログインとメール


class WebPrintLoginTest(unittest.IsolatedAsyncioTestCase):
    def make(self, ok: bool):
        page = FakePage(Recorder())
        page.url = webprint.LOGIN
        page.wait_for_url = AsyncMock(side_effect=None if ok else PlaywrightError("Timeout"))
        portal = SimpleNamespace(_start=AsyncMock(return_value=page), user_id="s", password="p")
        return webprint.WebPrint(portal), page

    async def test_wrong_password_is_not_sent_over_and_over(self):
        wp, page = self.make(ok=False)
        for _ in range(webprint.LOGIN_FAILURES_MAX):
            with self.assertRaisesRegex(LoginRequired, "ログインできませんでした"):
                await wp._login()
        sent = len(page.rec.clicks)
        self.assertEqual(sent, webprint.LOGIN_FAILURES_MAX)
        with self.assertRaisesRegex(LoginRequired, "しばらく"):
            await wp._login()
        self.assertEqual(len(page.rec.clicks), sent)
        # 時間がたてばまた試す
        wp._login_failures = [t - webprint.LOGIN_FAILURES_WINDOW_S for t in wp._login_failures]
        with self.assertRaisesRegex(LoginRequired, "ログインできませんでした"):
            await wp._login()

    async def test_success_clears_the_count(self):
        wp, page = self.make(ok=True)
        wp._login_failures = [time.monotonic()] * (webprint.LOGIN_FAILURES_MAX - 1)
        self.assertIs(await wp._login(), page)
        self.assertEqual(wp._login_failures, [])


class MailUnreadTest(unittest.IsolatedAsyncioTestCase):
    def make(self, pages: list[list[int]]) -> Mail:
        mail = Mail(SimpleNamespace(_started_at=1.0))
        mail._list = AsyncMock(side_effect=lambda _a, _f, page, *_: {
            "pages": len(pages), "mails": [{"uid": u, "unread": True} for u in pages[page - 1]] if page <= len(pages) else []})
        return mail

    async def look(self, pages, uid, first=1):
        mail = self.make(pages)
        found = await mail._unread_page("教育用", "F", uid, first)
        return found, [c.args[2] for c in mail._list.await_args_list]

    async def test_pages(self):
        pages = [[1, 2], [3, 4], [5]]
        self.assertEqual(await self.look(pages, 5), (3, [1, 2, 3]))
        self.assertEqual(await self.look(pages, 5, first=3), (3, [3]))  # 戻した後は、見つかったページから確かめる
        self.assertEqual(await self.look(pages, 1, first=3), (1, [3, 1]))
        self.assertEqual(await self.look(pages, 9), (None, [1, 2, 3]))
        self.assertEqual(await self.look(pages, 9, first=5), (None, [5, 1, 2, 3]))


if __name__ == "__main__":
    unittest.main()
