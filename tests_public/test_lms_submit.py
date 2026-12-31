"""Offline tests for submitting a Ku-LMS report: what is sent, when it must stop, and how the result is judged
(synthetic HTML, no personal data, no browser, no network. Nothing is ever submitted).

Run: python -m unittest discover -s tests_public -v
"""

import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import server
from kuport import lms
from kuport.evaluation import NotSent
from kuport.lms import BASE, Lms, judge_submission, parse_report, report_state
from kuport.portal import LoginRequired, PortalError
from kuport.webprint import fingerprint_bytes

MID = "REP0000001234567"


def report_html(files=(), status="未提出", answer="", note="", modes=("file",), button=True, slots=5,
                period="2026/12/01 00:00 ～ 2026/12/20 23:59"):
    """files: [(名前, ID)]。"""
    hide = lambda mode: "" if mode in modes else ' style="display:none"'  # noqa: E731
    links = "".join(f"<a onclick=\"formDownload('{fid}')\">{name}</a>" if fid else f"<a>{name}</a>" for name, fid in files)
    inputs = "".join(f'<input type="file" name="makeFile[{i}]">' for i in range(slots))
    return f"""<html><body><div class="breadCrumbBar"><a>架空の講義</a><a>第1回</a><span>課題1</span></div>
<form id="rptc_form"><table class="lms-form-table"><tr><th>提出期間</th><td>{period}</td></tr>
<tr><th>状況</th><td>{status}</td></tr><tr><th>提出後の訂正</th><td>可</td></tr></table>
<div id="HTMLEditor_subject">課題文</div>
<div id="text_input"{hide("text")}><textarea name="answer">{answer}</textarea></div>
<div id="file_input"{hide("file")}>{links}{inputs}</div><textarea name="note">{note}</textarea>
{'<button onclick="repoSubmit()">提出</button>' if button else ''}</form></body></html>"""


class FakePage:
    """提出画面のページ。操作を順に記録する。submit_error があれば、送信のときに失敗する。"""

    def __init__(self, submit_error=None):
        self.url, self.log, self.submit_error = f"{BASE}/lms/rptsRptc/entryReport;SID=x", [], submit_error

    async def fill(self, selector, value):
        self.log.append(("fill", selector, value))

    async def set_input_files(self, selector, upload):
        self.log.append(("file", selector, upload["name"], upload["buffer"]))

    async def evaluate(self, script, arg=None):
        if "delFile" in script:
            self.log.append(("delete", arg))
        elif "entryReport" in script:
            self.log.append(("submit",))
            if self.submit_error:
                raise self.submit_error

    @asynccontextmanager
    async def _navigation(self):
        yield

    def expect_navigation(self, **kwargs):
        return self._navigation()

    def did(self, kind):
        return [x[1:] for x in self.log if x[0] == kind]


class FakePortal:
    _started_at = 1.0

    async def _run(self, op):
        return await op()

    async def _run_once(self, op):
        try:
            return await op()
        except PortalError:
            raise
        except Exception as e:
            raise PortalError(str(e)) from e

    async def _settle(self, page):
        pass

    async def _content(self, page):
        return "<html><div class='messageArea'>画面のメッセージ</div></html>"


class SubmitBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "report.pdf"
        self.file.write_bytes(b"new content")
        for p in (patch.object(lms, "VERIFY_WAIT_S", 0), patch.object(lms, "now_jst", return_value=datetime(2026, 12, 7, 9)),
                  patch.dict(server._pending, clear=True), patch.dict(server._committed, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def make(self, before, after=(), confirm=None, submit_error=None):
        """confirm: 確認時の画面(省略時は before) / before: 確定時の画面 / after: 提出後に開き直すたびの画面。"""
        self.page = FakePage(submit_error)
        lm = Lms(FakePortal())
        reads = iter([confirm or before, *after])

        async def open_material(material_id, course, browser=False):
            html = before if browser else next(reads)
            if isinstance(html, Exception):
                raise html
            return (self.page if browser else None), html, "02"
        lm._open_material = AsyncMock(side_effect=open_material)
        return lm

    async def run_both(self, lm, **kwargs):
        """サーバーのツールで、確認 → 確定の順に呼ぶ。"""
        with patch.object(server, "lms", lm):
            preview = await server.submit_lms_report(MID, "架空の講義", **kwargs)
            self.assertEqual(self.page.log, [])  # 確認では何も操作しない
            self.assertNotIn("_pinned", preview)
            return preview, await server.submit_lms_report(MID, "架空の講義", confirm_token=preview["confirm_token"], **kwargs)


class SubmitTest(SubmitBase):
    async def test_new_file_is_confirmed(self):
        lm = self.make(report_html(), [report_html([("report.pdf", "N1")], "提出済")])
        _, result = await self.run_both(lm, file_paths=[str(self.file)])
        self.assertEqual(self.page.log, [("file", "input[name='makeFile[0]']", "report.pdf", b"new content"), ("submit",)])
        self.assertEqual((result["submitted"], result["submission_result"], result["status_after"], result["files_after"]),
                         (True, "confirmed", "提出済", ["report.pdf"]))
        self.assertNotIn("next_step", result)

    async def test_replace_deletes_only_confirmed_files_before_sending(self):
        lm = self.make(report_html([("old.pdf", "O1"), ("report.pdf", "O2")], "提出済"),
                       [report_html([("report.pdf", "N1")], "提出済")])
        preview, result = await self.run_both(lm, file_paths=[str(self.file)])
        self.assertEqual(preview["removed_files"], ["old.pdf", "report.pdf"])
        self.assertEqual([x[0] for x in self.page.log], ["delete", "delete", "file", "submit"])
        self.assertEqual(self.page.did("delete"), [("O1",), ("O2",)])
        self.assertTrue(result["submitted"])

    async def test_keep_existing_deletes_nothing(self):
        lm = self.make(report_html([("old.pdf", "O1")], "提出済"),
                       [report_html([("old.pdf", "O1"), ("report.pdf", "N1")], "提出済")])
        _, result = await self.run_both(lm, file_paths=[str(self.file)], keep_existing_files=True)
        self.assertEqual(self.page.did("delete"), [])
        self.assertTrue(result["submitted"])

    async def test_answer_and_comment(self):
        lm = self.make(report_html(modes=("text",)),
                       [report_html(modes=("text",), status="提出済", answer="1行目\r\n2行目", note="よろしく")])
        _, result = await self.run_both(lm, answer="1行目\n2行目", comment="よろしく")
        self.assertEqual(self.page.did("fill"), [("textarea[name='answer']", "1行目\n2行目"), ("textarea[name='note']", "よろしく")])
        self.assertTrue(result["submitted"])

    async def test_slow_reflection_is_checked_once_more(self):
        lm = self.make(report_html(), [report_html(), report_html([("report.pdf", "N1")], "提出済")])
        _, result = await self.run_both(lm, file_paths=[str(self.file)])
        self.assertTrue(result["submitted"])

    async def test_not_accepted_is_reported_and_can_be_retried(self):
        lm = self.make(report_html(), [report_html(), report_html(), report_html()])
        _, result = await self.run_both(lm, file_paths=[str(self.file)])
        self.assertEqual((result["submitted"], result["submission_result"]), (False, "not_accepted"))
        self.assertEqual(result["message"], "画面のメッセージ")
        self.assertEqual(len(self.page.did("submit")), 1)  # 自動では送り直さない
        with patch.object(server, "lms", lm):
            self.assertIn("confirm_token", await server.submit_lms_report(MID, "架空の講義", [str(self.file)]))

    async def test_unreadable_after_submit_stays_unverified_and_blocks_resend(self):
        lm = self.make(report_html(), [PortalError("開けません"), report_html()])
        _, result = await self.run_both(lm, file_paths=[str(self.file)])
        self.assertEqual((result["submitted"], result["submission_result"]), (None, "sent_unverified"))
        self.assertIn("開けません", result["status_check"])
        with patch.object(server, "lms", lm), self.assertRaisesRegex(Exception, "さきほど確定"):
            await server.submit_lms_report(MID, "架空の講義", [str(self.file)])


class StopBeforeSendingTest(SubmitBase):
    async def assert_not_sent(self, lm, message, **kwargs):
        with self.assertRaisesRegex(NotSent, message) as caught:
            await self.run_both(lm, **kwargs)
        self.assertIn("まだ提出していません", str(caught.exception))
        self.assertEqual(self.page.log, [])
        self.assertEqual(server._committed, {})  # すぐ確認からやり直せる

    async def test_files_on_lms_changed_after_confirmation(self):
        old, added = ("old.pdf", "O1"), ("自分で出した.pdf", "O2")
        for confirm, now in (([], [added]), ([old], [old, added]), ([old], [("old.pdf", "O9")]), ([old], [])):
            with self.subTest(confirm=confirm, now=now):
                await self.assert_not_sent(self.make(report_html(now, "提出済"), confirm=report_html(confirm, "提出済")),
                                           "Ku-LMS に出ている", file_paths=[str(self.file)])

    async def test_answer_or_status_changed_after_confirmation(self):
        text = {"modes": ("text",)}
        await self.assert_not_sent(self.make(report_html(answer="画面で書いた", **text), confirm=report_html(**text)),
                                   "Ku-LMS に出ている", answer="回答")
        await self.assert_not_sent(self.make(report_html(status="提出済", **text), confirm=report_html(**text)),
                                   "Ku-LMS に出ている", answer="回答")

    async def test_harmless_differences_do_not_stop(self):
        text = {"modes": ("text",)}
        lm = self.make(report_html(status="未提出", answer="a\nb", **text), [report_html(status="提出済", answer="c", **text)],
                       confirm=report_html(status="未参照", answer="a\r\nb", **text))
        _, result = await self.run_both(lm, answer="c")
        self.assertTrue(result["submitted"])

    async def test_changed_comment_terms_and_draft_stop_before_any_edit(self):
        original = report_html(answer="a  b", note="メモ", modes=("text",))
        for old, new, label in (("メモ", "別のコメント", "コメント"), ("12/20", "12/15", "提出期限"),
                                ("12/01", "12/02", "提出期間"), (">可<", ">不可<", "訂正可否"),
                                ("未提出", "一時保存", "提出状況"), ("a  b", "a b", "回答")):
            with self.subTest(label=label):
                lm = self.make(original.replace(old, new), confirm=original)
                await self.assert_not_sent(lm, label, answer="新しい回答", comment="新しいコメント")

    async def test_comment_is_checked_even_when_not_replacing_it(self):
        old = report_html(note="旧コメント")
        lm = self.make(report_html(note="新コメント"), confirm=old)
        await self.assert_not_sent(lm, "コメント", file_paths=[str(self.file)])

    async def test_existing_comment_shown_and_line_endings_normalized(self):
        lm = self.make(report_html(note="a\nb", modes=("text",)),
                       [report_html(status="提出済", answer="回答", note="a\nb", modes=("text",))],
                       confirm=report_html(note="a\r\nb", modes=("text",)))
        preview, result = await self.run_both(lm, answer="回答")
        self.assertEqual(preview["current_comment"].splitlines(), ["a", "b"])
        self.assertTrue(result["submitted"])

    async def test_login_failure_before_sending(self):
        lm = self.make(report_html())
        opened = lm._open_material.side_effect

        async def fail_in_browser(material_id, course, browser=False):
            if browser:
                raise LoginRequired("ログインが必要です")
            return await opened(material_id, course)
        lm._open_material.side_effect = fail_in_browser
        await self.assert_not_sent(lm, "ログインが必要です", file_paths=[str(self.file)])

    async def test_local_file_changed_after_confirmation(self):
        lm = self.make(report_html())
        state = report_state(parse_report(report_html()))
        with self.assertRaisesRegex(NotSent, "中身が変わった"):
            await lm.submit_report(MID, "架空の講義", [self.file], None, None, commit=True,
                                   expected_files=[fingerprint_bytes(b"confirmed content")], expected_state=state)
        self.assertEqual(self.page.log, [])

    async def test_commit_without_confirmed_state(self):
        with self.assertRaisesRegex(NotSent, "確認時の提出状況"):
            await self.make(report_html(modes=("text",))).submit_report(
                MID, None, [], "x", None, commit=True, expected_files=[])

    async def test_failure_while_sending_is_not_called_unsent(self):
        lm = self.make(report_html(), submit_error=RuntimeError("途中で切れました"))
        with self.assertRaises(PortalError) as caught:
            await self.run_both(lm, file_paths=[str(self.file)])
        self.assertNotIsInstance(caught.exception, NotSent)
        self.assertEqual(len(server._committed), 1)  # 送れているかもしれないので、続けては送らせない

    async def test_rejected_at_confirmation(self):
        files = [str(self.file)]
        cases = [
            (report_html(button=False), {"file_paths": files}, "ボタンがありません"),
            (report_html(modes=("text",)), {"file_paths": files}, "回答欄に書く形式"),
            (report_html(), {"answer": "x"}, "回答欄がありません"),
            (report_html(), {}, "提出する内容がありません"),
            (report_html([("a", "1")], slots=1), {"file_paths": files, "keep_existing_files": True}, "1 個まで"),
            (report_html([("a", None)]), {"file_paths": files}, "ID が画面から読めなかった"),
        ]
        for html, kwargs, message in cases:
            with self.subTest(message), self.assertRaisesRegex(PortalError, message):
                await self.run_both(self.make(html), **kwargs)
            self.assertEqual(self.page.log, [])


class JudgeTest(unittest.TestCase):
    def judge(self, before, after, names=(), replace=False, answer=None, comment=None):
        return judge_submission(report_state(parse_report(before)), parse_report(after), list(names), replace, answer, comment)[0]

    def test_same_name_replacement_needs_a_new_file(self):
        old = report_html([("r.pdf", "O1")], "提出済")
        self.assertIs(self.judge(old, old, ["r.pdf"], True), False)
        self.assertIs(self.judge(old, report_html([("r.pdf", "N1")], "提出済"), ["r.pdf"], True), True)
        self.assertIsNone(self.judge(old, report_html([("r.pdf", None)], "提出済"), ["r.pdf"], True))

    def test_uncertain_results_are_none(self):
        new = report_html()
        cases = [
            (report_html([("r.pdf", "N1")], "一時保存"), ["r.pdf"], {}),          # 出ているが提出済ではない
            (report_html([("別の名前.pdf", "N1")], "提出済"), ["r.pdf"], {}),      # 名前が違う
            (report_html([], "提出済"), ["r.pdf"], {}),                            # 提出済なのにファイルがない
            (report_html([("r.pdf", "N1")], "提出済"), ["r.pdf"], {"comment": "x"}),  # コメントだけ確かめられない
        ]
        for after, names, extra in cases:
            with self.subTest(after=after[-300:]):
                self.assertIsNone(self.judge(new, after, names, **extra))


class HandOverTest(unittest.IsolatedAsyncioTestCase):
    def make(self, landed, last_ok=0.0, add_error=None):
        async def goto(url, **kwargs):
            self.visited.append(url)
            page.url = landed
        self.visited = []
        page = SimpleNamespace(url="about:blank", goto=goto, context=SimpleNamespace(add_cookies=AsyncMock(side_effect=add_error)))
        portal = SimpleNamespace(_started_at=2.0, _start=AsyncMock(return_value=page), before_close=[])
        lm = Lms(portal)
        lm._sso_login = AsyncMock(return_value=page)
        lm._kept, lm._last_ok = lms._KeptSession("S1", [{"name": "c"}], "UA"), last_ok
        return lm, page

    async def test_browser_takes_over_without_login(self):
        with patch.object(lms, "_monotonic", return_value=100.0):
            lm, page = self.make(f"{BASE}/lms/homeHoml/;SID=S1")
            await lm._logged_in_page()
        page.context.add_cookies.assert_awaited_once_with([{"name": "c"}])
        self.assertEqual(self.visited, [f"{BASE}/lms/homeHoml/;SID=S1"])
        lm._sso_login.assert_not_awaited()
        self.assertEqual((lm._kept, lm._cached_sid()), (None, "S1"))

    async def test_expired_old_or_unusable_session_logs_in(self):
        home = f"{BASE}/lms/homeHoml/;SID=S1"
        for landed, now, error, visits in ((f"{BASE}/lms/error/notLogin", 100.0, None, 1), (home, 99999.0, None, 0),
                                           (home, 100.0, RuntimeError("渡せない"), 0)):
            with self.subTest(landed=landed, now=now, error=error), patch.object(lms, "_monotonic", return_value=now):
                lm, _ = self.make(landed, add_error=error)
                await lm._logged_in_page()
                self.assertEqual(len(self.visited), visits)
                lm._sso_login.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
