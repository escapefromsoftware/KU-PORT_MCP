"""Offline tests for opening Ku-LMS pages over direct HTTP, the short assignment cache, the one-pass course
evaluation wizard and the reservation-site reads (no personal data, no browser).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from kuport import lms, yoyaku
from kuport.lms import Lms, form_fields, parse_material, parse_report, report_page_from_raw
from kuport.portal import LoginRequired, Portal, PortalError

MID = "REP0000001234567"
SRY = "SRY0000007654321"

COURSE_PAGE = f"""<html><body><table class="lms-corscoll-table">
<tr class="accordionHeader"><td><span class="courseFolderName">第1回</span></td><td>-</td><td>-</td><td>-</td></tr>
<tr class="kyozaiHidden"><td><table>
<tr><td class="kyozaititleCell" id="{MID}"><i title="レポート"></i><a onclick="kyozaiTitleLink('{MID}','02')">ワークシート</a></td><td>-</td><td>提出済</td></tr>
<tr><td class="kyozaititleCell" id="{SRY}"><i title="資料"></i><a onclick="kyozaiTitleLink('{SRY}','01')">資料</a></td><td>-</td><td>参照済</td></tr>
<tr><td class="kyozaititleCell" id="TST0000000000001"><i title="テスト"></i><a onclick="kyozaiTitleLink('TST0000000000001','03')">テスト</a></td><td>-</td><td>未実施</td></tr>
</table></td></tr></table></body></html>"""

# サーバーが返すままのレポートの画面(課題文はスクリプトの中、回答欄はスクリプトで隠す)
RAW_REPORT = """<html><body><div class="breadCrumbBar"><a>講義</a><a>第1回</a><span>ワークシート</span></div>
<script type="text/javascript">
  $(function(){
       $("#text_input").css("display","none");
  });
  $(function(){
      var subjectCon = '&lt;p&gt;授業の3日後までに &lt;a href=&quot;https://example.com/x&quot;&gt;ワークシート&lt;/a&gt; を出す。&lt;/p&gt;';
      subjectCon = decodeURIComponent(subjectCon);
  });
</script>
<form id="rptc_form" action="/lms/rptsRptc/">
<table class="lms-form-table"><tr><th>提出期間</th><td>2026/12/01 00:00 ～ 2026/12/20 23:59</td></tr>
<tr><th>状況</th><td>提出済</td></tr></table>
<input type="hidden" name="kadai" value=""><div id="HTMLEditor_subject"></div>
<div class="cs_inVox" id="text_input"><textarea name="answer"></textarea></div>
<div class="cs_inVox" id="file_input"><input type="file" name="makeFile[0]"></div>
<button onclick="repoSubmit()">提出</button>
</form></body></html>"""

RAW_MATERIAL = """<html><body><form id="srcl_form" action="/lms/srcsSrcl/">
<input type="hidden" name="fileId" value=""><input type="hidden" name="returnPath" value="corsColl">
<input type="checkbox" name="off"><input type="checkbox" name="on" checked value="1">
<select name="sel"><option value="a">A</option><option value="b" selected>B</option></select>
<input type="submit" name="go" value="送信"><input type="hidden" name="dis" value="x" disabled>
<table><tr><td data-label="資料名">資料</td></tr></table>
</form></body></html>"""


class FakePortal:
    def __init__(self):
        self._started_at = 1.0
        self.page = SimpleNamespace(url="https://ku-port.example/portal")

    async def _run(self, op):
        return await op()

    async def _run_once(self, op):
        return await op()

    async def _start(self):
        return self.page


class RawPageTest(unittest.TestCase):
    def test_report_page_gets_task_and_hidden_text_box(self):
        data = parse_report(report_page_from_raw(RAW_REPORT))
        self.assertEqual(data["task"], "授業の3日後までに ワークシート を出す。")
        self.assertEqual(data["task_urls"], ["https://example.com/x"])
        self.assertEqual(data["answer_modes"], ["file"])
        self.assertTrue(data["can_submit"])

    def test_report_page_without_task_script_is_none(self):
        self.assertIsNone(report_page_from_raw(RAW_REPORT.replace("var subjectCon", "var other")))

    def test_report_decodes_javascript_before_uri_and_html(self):
        raw = r"日本語\u3042\uD83D\uDE00\r\n\x25E6%96%87 &amp;"
        html = RAW_REPORT.replace("授業の3日後までに", raw).replace("https://example.com/x", r"https:\/\/example.com\/x")
        data = parse_report(report_page_from_raw(html))
        self.assertEqual(data["task"], "日本語あ😀\n文 & ワークシート を出す。")
        self.assertEqual(data["task_urls"], ["https://example.com/x"])
        self.assertEqual(data["answer_modes"], ["file"])

    def test_report_preserves_literal_escapes_and_quotes(self):
        raw = r"""A\'B "C" \"D\" \\n \\u3042 C:\\temp\\file"""
        html = RAW_REPORT.replace("授業の3日後までに", raw)
        task = parse_report(report_page_from_raw(html))["task"]
        self.assertEqual(task, r"""A'B "C" "D" \n \u3042 C:\temp\file ワークシート を出す。""")

    def test_bad_subject_encoding_defers_to_browser(self):
        for raw in (r"\u12", r"\xZZ", r"\uD800", r"\uDC00", "%E3%81"):
            with self.subTest(raw=raw):
                self.assertIsNone(report_page_from_raw(RAW_REPORT.replace("授業の3日後までに", raw)))

    def test_form_fields_follow_form_data(self):
        self.assertEqual(form_fields(RAW_MATERIAL, "srcl_form"),
                         {"fileId": "", "returnPath": "corsColl", "on": "1", "sel": "b"})
        with self.assertRaises(PortalError):
            form_fields(RAW_MATERIAL, "rptc_form")


class OpenMaterialTest(unittest.IsolatedAsyncioTestCase):
    def make_lms(self, material_page=None):
        lm = Lms(FakePortal())
        lm._resolve_course = AsyncMock(return_value={"course_id": "KOG1", "name": "講義"})
        pages = {"/lms/homeHoml/linkKougi": COURSE_PAGE,
                 "/lms/corsColl/linkKyozaiTitle": material_page if material_page is not None else RAW_REPORT}

        async def request(method, path, form=None, **kwargs):
            return pages[path], path
        lm._request = AsyncMock(side_effect=request)
        lm._open_course = AsyncMock(return_value=("PAGE", COURSE_PAGE, {"course_id": "KOG1"}))
        lm._eval_nav = AsyncMock(return_value=RAW_REPORT)
        return lm

    async def test_direct_http_opens_report_without_browser(self):
        lm = self.make_lms()
        page, html, kind = await lm._open_material(MID, "講義")
        self.assertIsNone(page)
        self.assertEqual(kind, "02")
        self.assertEqual(parse_report(html)["answer_modes"], ["file"])
        self.assertEqual(lm._course_of[MID], "KOG1")
        lm._open_course.assert_not_awaited()
        form = lm._request.await_args_list[-1].kwargs["form"]
        self.assertEqual((form["kyozaiId"], form["kyozaiSyCdHidden"]), (MID, "02"))

    async def test_submit_uses_browser(self):
        lm = self.make_lms()
        page, _, _ = await lm._open_material(MID, "講義", browser=True)
        self.assertEqual(page, "PAGE")
        lm._request.assert_not_awaited()

    async def test_unreadable_direct_page_falls_back_to_browser(self):
        lm = self.make_lms(material_page="<html>別の画面</html>")
        page, _, kind = await lm._open_material(MID, "講義")
        self.assertEqual((page, kind), ("PAGE", "02"))
        lm._eval_nav.assert_awaited_once()

    async def test_unknown_subject_escape_opens_report_in_browser(self):
        lm = self.make_lms(material_page=RAW_REPORT.replace("授業の3日後までに", r"\u{3042}"))
        page, _, kind = await lm._open_material(MID, "講義")
        self.assertEqual((page, kind), ("PAGE", "02"))
        lm._eval_nav.assert_awaited_once()

    async def test_not_in_course_and_not_openable_raise_without_browser(self):
        lm = self.make_lms()
        with self.assertRaisesRegex(PortalError, "この講義の教材にない"):
            await lm._open_material("REP0000009999999", "講義")
        with self.assertRaisesRegex(PortalError, "テストです。このツールでは開きません。.*start_lms_quiz"):
            await lm._open_material("TST0000000000001", "講義")
        lm._open_course.assert_not_awaited()

    async def test_only_the_quiz_tools_open_a_quiz_and_nothing_else(self):
        lm = self.make_lms()
        page, _, kind = await lm._open_material("TST0000000000001", "講義", browser=True, kinds=("03",))
        self.assertEqual((page, kind), ("PAGE", "03"))
        self.assertIn("'TST0000000000001','03'", lm._eval_nav.await_args.args[1])
        lm._eval_nav.reset_mock()
        with self.assertRaisesRegex(PortalError, "レポートです。テストの material_id"):
            await lm._open_material(MID, "講義", browser=True, kinds=("03",))
        with self.assertRaisesRegex(PortalError, "start_lms_quiz"):
            await lm._open_material("TST0000000000001", "講義", browser=True)
        lm._eval_nav.assert_not_awaited()

    async def test_login_required_is_not_swallowed(self):
        lm = self.make_lms()
        lm._request = AsyncMock(side_effect=LoginRequired("ログインが必要です。"))
        with self.assertRaises(LoginRequired):
            await lm._open_material(MID, "講義")

    async def test_material_downloads_without_browser_page(self):
        lm = self.make_lms(material_page=RAW_MATERIAL)
        lm._sid_cache = ("SID1", 1.0)
        lm._download = AsyncMock(return_value=Path("saved.pdf"))
        with patch.object(lms, "parse_material", return_value={
                "course": "講義", "title": "資料", "lesson": None,
                "items": [{"type": "file", "name": "a.pdf", "file_id": "F1"}]}), \
                patch.object(lms, "Drive"):
            data = await lm.material(SRY, "講義", download_dir=Path("out"))
        self.assertEqual(data["items"][0]["saved"], ["saved.pdf"])
        args = lm._download.await_args.args
        self.assertEqual((args[0], args[3]), (RAW_MATERIAL, "SID1"))


class NoticeAndLinkTest(unittest.IsolatedAsyncioTestCase):
    DETAIL = '<table class="lms-form-table"><tr><th>タイトル</th><td>休講</td></tr></table>'

    async def test_notice_detail_over_http(self):
        lm = Lms(FakePortal())
        lm._request_pair = AsyncMock(return_value=("", self.DETAIL))
        lm._notice_list_page = AsyncMock()
        detail = await lm.notice_detail("INF0000010270502")
        self.assertEqual(detail, {"title": "休講", "notice_id": "INF0000010270502"})
        second = lm._request_pair.await_args.args[1]
        self.assertEqual(second[:2], ("POST", "/lms/infrInfr/index"))
        self.assertEqual((second[2]["infId"], second[2]["allTransitionFlg"]), ("INF0000010270502",) * 2)
        lm._notice_list_page.assert_not_awaited()

    async def test_notice_detail_falls_back_to_browser(self):
        lm = Lms(FakePortal())
        lm._request_pair = AsyncMock(return_value=("", "<html>別の画面</html>"))
        lm._notice_list_page = AsyncMock(return_value=("PAGE", ""))
        lm._eval_nav = AsyncMock(return_value=self.DETAIL)
        self.assertEqual((await lm.notice_detail("INF1"))["title"], "休講")
        lm._eval_nav.assert_awaited_once()

    async def test_save_link_reads_course_page_over_http(self):
        lm = Lms(FakePortal())
        lm._resolve_course = AsyncMock(return_value={"course_id": "KOG1", "name": "講義"})
        lm._request = AsyncMock(return_value=(COURSE_PAGE, ""))
        lm._open_course = AsyncMock()
        drive = SimpleNamespace(save=AsyncMock(return_value=[{"path": "x"}]))
        with patch.object(lms, "Drive", return_value=drive):
            res = await lm.save_link("https://drive.google.com/file/d/abcdefghijklmnopqrstuvwxyz/view", "講義", Path("out"), "第1回")
        self.assertEqual(res["course"], "講義")
        self.assertEqual(drive.save.await_args.args[1], Path("out") / "講義" / "01 第1回")
        lm._open_course.assert_not_awaited()


def notice_list_html(count: int, total: int) -> str:
    rows = "".join(
        f"<tr><td>一般</td><td><a onclick=\"clickTitle('INF{i:012d}')\">お知らせ{i}</a></td>"
        f"<td>送信者</td><td>2026/12/01</td><td>-</td><td></td></tr>" for i in range(count))
    return (f"<div>1 - {count} / {total}件中</div><table><tr><th>カテゴリ</th><th>タイトル</th></tr>"
            f"{rows}</table>")


class NoticeListTest(unittest.IsolatedAsyncioTestCase):
    """infrInal/index は保存済みの表示件数(既定 10)で返すので、足りなければ updateLimit で件数を変える。"""

    def make(self, index_count: int, total: int, update=None):
        lm = Lms(FakePortal())
        lm._request_pair = AsyncMock(return_value=("", notice_list_html(index_count, total)))

        async def request(method, path, form=None, **kwargs):
            assert path == "/lms/infrInal/updateLimit"
            return notice_list_html(min(int(form["limit"]), total), total), path
        lm._request = AsyncMock(side_effect=update or request)
        return lm

    def assert_pair(self, lm):
        first, second = lm._request_pair.await_args.args
        self.assertEqual((first[:2], second[:2]), (("POST", "/lms/infrInfl/"), ("POST", "/lms/infrInal/index")))

    async def test_enough_items_from_index_skips_update_limit(self):
        lm = self.make(100, 102)
        data = await lm.notices(limit=20)
        self.assertEqual((len(data["items"]), data["total"]), (20, 102))
        lm._request.assert_not_awaited()
        self.assert_pair(lm)

    async def test_update_limit_when_index_returns_saved_ten(self):
        lm = self.make(10, 102)
        data = await lm.notices(limit=100)
        self.assertEqual((len(data["items"]), data["total"]), (100, 102))
        method, path, form = lm._request.await_args.args
        self.assertEqual((method, path), ("POST", "/lms/infrInal/updateLimit"))
        self.assertEqual(form, {"sortKey": "-6", "page": "1", "limit": "100", "infType": "00", "readFlg": "1",
                                "allTransitionFlg": "", "infId": ""})
        self.assertFalse(lm._request.await_args.kwargs["relogin"])

    async def test_limit_rounds_up_to_page_size_and_slices(self):
        lm = self.make(10, 102)
        data = await lm.notices(limit=15)
        self.assertEqual(len(data["items"]), 15)
        self.assertEqual(lm._request.await_args.args[2]["limit"], "20")

    async def test_total_below_limit_skips_update_limit(self):
        lm = self.make(5, 5)
        data = await lm.notices(limit=100)
        self.assertEqual((len(data["items"]), data["total"]), (5, 5))
        lm._request.assert_not_awaited()

    async def test_session_expiry_during_update_limit_restarts_from_list(self):
        calls = []

        async def update(method, path, form=None, **kwargs):
            calls.append(path)
            if len(calls) == 1:
                lm._sid_cache = None  # _request はセッション切れのとき SID を忘れて PortalError にする
                raise PortalError("Ku-LMS の画面を開けませんでした(HTTP 200, .../lginLgir/)。")
            return notice_list_html(100, 102), path
        lm = self.make(10, 102, update=update)
        lm._sid_cache = ("SID1", 1.0)
        data = await lm.notices(limit=100)
        self.assertEqual(len(data["items"]), 100)
        self.assertEqual(lm._request_pair.await_count, 2)  # infrInfl/ + index からやり直した
        self.assertEqual(calls, ["/lms/infrInal/updateLimit"] * 2)

    async def test_update_limit_error_with_live_session_is_raised(self):
        lm = self.make(10, 102, update=AsyncMock(side_effect=PortalError("HTTP 500")))
        lm._sid_cache = ("SID1", 1.0)
        with self.assertRaises(PortalError):
            await lm.notices(limit=100)
        self.assertEqual(lm._request_pair.await_count, 1)


class AssignmentsCacheTest(unittest.IsolatedAsyncioTestCase):
    def make_lms(self):
        lm = Lms(FakePortal())
        self.calls = 0

        async def fresh(full_check, include_learning_support):
            self.calls += 1
            lm.assignments_info = {"source": "courses", "full_check": full_check}
            return [{"material_id": f"M{self.calls}"}]
        lm._assignments_fresh = fresh
        return lm

    def setUp(self):
        env = patch.dict("os.environ", {"KULMS_ASSIGNMENTS_CACHE_SECONDS": "60"})
        env.start()
        self.addCleanup(env.stop)
        self.now = [100.0]
        clock = patch.object(lms, "_monotonic", side_effect=lambda: self.now[0])
        clock.start()
        self.addCleanup(clock.stop)

    async def test_hit_then_expires(self):
        lm = self.make_lms()
        first = await lm.assignments()
        self.now[0] += 30
        again = await lm.assignments()
        self.assertEqual((again, self.calls), (first, 1))
        self.assertEqual(lm.assignments_info, {"source": "courses", "full_check": False, "cached": True,
                                               "cache_age_s": 30.0})
        again[0]["material_id"] = "changed"  # 返した一覧を書き換えても控えは変わらない
        self.assertEqual((await lm.assignments())[0]["material_id"], "M1")
        self.now[0] += 31
        self.assertEqual((await lm.assignments())[0]["material_id"], "M2")
        self.assertNotIn("cached", lm.assignments_info)

    async def test_full_check_bypasses_and_refreshes(self):
        lm = self.make_lms()
        await lm.assignments()
        self.assertEqual((await lm.assignments(full_check=True))[0]["material_id"], "M2")
        self.assertEqual((await lm.assignments())[0]["material_id"], "M2")
        self.assertEqual(self.calls, 2)

    async def test_browser_restart_and_zero_ttl_disable(self):
        lm = self.make_lms()
        await lm.assignments()
        lm.portal._started_at = 2.0
        await lm.assignments()
        self.assertEqual(self.calls, 2)
        with patch.dict("os.environ", {"KULMS_ASSIGNMENTS_CACHE_SECONDS": "0"}):
            await lm.assignments()
        self.assertEqual(self.calls, 3)

    async def test_submit_commit_drops_cache_even_on_failure(self):
        lm = self.make_lms()
        await lm.assignments()
        lm._open_material = AsyncMock(side_effect=PortalError("送れませんでした"))
        with self.assertRaises(PortalError):
            await lm.submit_report(MID, "講義", [], "回答", None, commit=True)
        self.assertIsNone(lm._assignments_cache)
        await lm.assignments()
        self.assertEqual(self.calls, 2)

    async def test_preview_keeps_cache(self):
        lm = self.make_lms()
        await lm.assignments()
        lm._open_material = AsyncMock(side_effect=PortalError("確認だけ"))
        with self.assertRaises(PortalError):
            await lm.submit_report(MID, "講義", [], "回答", None, commit=False)
        self.assertIsNotNone(lm._assignments_cache)


class CourseEvalsTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_wizard_pass_reads_both_screens(self):
        portal = Portal.__new__(Portal)
        portal._lock = asyncio.Lock()
        portal._run = lambda op: op()
        portal._grades_step = AsyncMock(side_effect=lambda code, page=None: f"page-{code}")
        portal._content = AsyncMock(side_effect=lambda page: f"<html>{page}</html>")
        self.assertEqual(await portal.course_evals(), ("<html>page-Kmd011</html>", "<html>page-Kmd012</html>"))
        self.assertEqual([c.args for c in portal._grades_step.await_args_list], [("Kmd011",), ("Kmd012", "page-Kmd011")])


class FakeResponse:
    def __init__(self, url, body, ok=True):
        self.url, self._body, self.ok = url, body, ok

    async def text(self):
        return self._body


class ReservationReadTest(unittest.IsolatedAsyncioTestCase):
    def make(self, response=None, error=None):
        portal = FakePortal()
        get = AsyncMock(return_value=response, side_effect=error)
        portal.page.context = SimpleNamespace(request=SimpleNamespace(get=get))
        portal._content = AsyncMock(return_value="<div class='reserve-box'>ブラウザ</div>")
        res = yoyaku.Reservations(portal)
        res._open = AsyncMock(return_value="PAGE")
        return res

    async def test_reads_without_moving_the_browser(self):
        res = self.make(FakeResponse(yoyaku.BUS_MYPAGE, "<div class='reserve-box'>直接</div>"))
        self.assertIn("直接", await res._read(yoyaku.BUS_MYPAGE))
        res._open.assert_not_awaited()

    async def test_falls_back_to_browser_login(self):
        cases = [
            self.make(FakeResponse("https://idp.example/secioss/login", "<form>ログイン</form>")),
            self.make(FakeResponse(f"https://{yoyaku.HOST}/Shibboleth.sso/SAML2/POST", "<div class='reserve-box'></div>")),
            self.make(FakeResponse(yoyaku.LSC_LIST, "<html>別の画面</html>")),
            self.make(error=RuntimeError("接続できません")),
        ]
        for res in cases:
            self.assertIn("ブラウザ", await res._read(yoyaku.LSC_LIST))
            res._open.assert_awaited_once_with(yoyaku.LSC_LIST)

    async def test_login_required_from_browser_propagates(self):
        res = self.make(FakeResponse("https://idp.example/secioss/login", ""))
        res._open = AsyncMock(side_effect=LoginRequired("ワンタイムパスワードが必要です。"))
        with self.assertRaises(LoginRequired):
            await res._read(yoyaku.BUS_MYPAGE)


if __name__ == "__main__":
    unittest.main()
