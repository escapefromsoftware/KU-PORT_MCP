"""Offline tests for taking a Ku-LMS quiz: what is read, what is saved, when it must stop, and how the result is judged
(synthetic HTML and questions, no personal data, no browser, no network. Nothing is ever started or submitted).

Run: python -m unittest discover -s tests_public -v
"""

import re
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import server
from mcp.server.mcpserver.exceptions import ToolError
from kuport import quiz
from kuport.lms import Lms
from kuport.portal import NotSent, Portal, PortalError
from kuport.quiz import Quiz, parse_question, parse_review, parse_start, screen_of

MID = "TES0000001234567"
Q1, Q2, Q3 = "TEM0000000000001", "TEM0000000000002", "TEM0000000000003"


def start_html(status="未実施", retake="許可しない", limit="-", button=True, count=2,
               period="2030/12/01 (日) 08:30 から 2030/12/20 (金) 23:59 まで"):
    return f"""<html><body><ul class="breadCrumb"><li>HOME</li><li>架空の講義</li><li>第1回</li><li>確認問題</li></ul>
<form id="star_form"><table><tr><th>問題数</th><td>{count}</td></tr><tr><th>満点</th><td>10点</td></tr>
<tr><th>制限時間</th><td>{limit}</td></tr><tr><th>状況</th><td>{status}</td></tr><tr><th>再受験</th><td>{retake}</td></tr>
<tr><th>公開期間</th><td>{period}</td></tr><tr><th>結果公開日時</th><td>-</td></tr></table>
{'<button onclick="formStart();">テスト開始</button>' if button else ''}</form></body></html>"""


def choices(labels, answer=None, kind="radio"):
    items = "".join(f'<li><label><input type="{kind}" name="ans" id="choice0_{i}"{" checked" if x == answer else ""}>'
                    f'({i + 1}): {x}</label></li>' for i, x in enumerate(labels))
    return f'<div class="testAnsVox"><ul>{items}</ul></div>'


def question_html(no, total, qid, text, area, points="配点: 5点"):
    return f"""<html><body><form id="quee_form"><div class="centerLabel">{no} / {total}</div>
<div class="lms-category-title">No.{no} ({points})</div><input type="checkbox" name="minaosi" value="{qid}">
<div class="testProbVox"><div id="HTMLEditor_mondai"><script>var x = "見せない";</script>{text}</div>{area}</div></form></body></html>"""


def review_html(rows):
    """rows: [(ID, 解答したか)]。"""
    body = "".join(f"""<tr><td data-label="No."><a onclick="formTstJissi('{qid}');">{i}</a></td>
<td data-label="解答">{'済' if done else '未'}</td></tr>""" for i, (qid, done) in enumerate(rows, 1))
    return f'<html><body><form id="tstsHead"></form><form id="chkl_form"><table>{body}</table></form></body></html>'


class ParserTest(unittest.TestCase):
    def test_start(self):
        info = parse_start(start_html())
        self.assertEqual(info, {
            "title": "確認問題", "course": "架空の講義", "lesson": "第1回", "status": "未実施", "question_count": 2,
            "points": "10点", "time_limit": None, "retake": "許可しない",
            "period": "2030/12/01 (日) 08:30 から 2030/12/20 (金) 23:59 まで", "deadline": "2030-12-20T23:59",
            "results_open": None, "can_start": True})
        self.assertEqual(parse_start(start_html(limit="30分"))["time_limit"], "30分")
        self.assertFalse(parse_start(start_html(button=False))["can_start"])

    def test_start_without_the_conditions_is_an_error(self):
        # 状況や再受験の可否が読めないまま始めさせない
        for html in ("<html><form id='star_form'></form></html>", "<html></html>",
                     start_html().replace("<th>再受験</th>", "<th>別の欄</th>")):
            with self.subTest(html=html[:40]), self.assertRaises(PortalError):
                parse_start(html)

    def test_only_an_explicit_dash_means_unlimited(self):
        for dash in ("-", "‐", "－"):
            self.assertIsNone(parse_start(start_html(limit=dash))["time_limit"])
        for html in (start_html(limit=""), start_html(limit="  "), start_html(limit="2分").replace("制限時間", "解答時間"),
                     start_html().replace("<th>状況", "<th>制限時間</th><td>5分</td></tr><tr><th>状況")):
            with self.subTest(html=html), self.assertRaisesRegex(PortalError, "制限時間"):
                parse_start(html)

    def test_question(self):
        q = parse_question(question_html(2, 3, Q2, "<p>空の色は？</p>", choices(["青", "赤"], "赤")))
        self.assertEqual(q, {"no": 2, "total": 3, "question_id": Q2, "points": 5, "question": "空の色は？", "images": 0,
                             "type": "選択", "options": ["青", "赤"], "answer": "赤",
                             "_inputs": {"青": "choice0_0", "赤": "choice0_1"}})
        self.assertIsNone(parse_question(question_html(1, 1, Q1, "問", choices(["青", "赤"])))["answer"])

    def test_question_that_cannot_be_answered_by_text_is_unsupported(self):
        two = choices(["青", "赤"])
        for name, area in {
            "複数選択": choices(["青", "赤"], kind="checkbox"),
            "記述": '<div class="testAnsVox"><textarea name="ans"></textarea></div>',
            "穴埋め": '<div class="testAnsVox"><input type="text" name="ans"></div>',
            "同じ文字の選択肢": choices(["青", "青"]),
            "画像の選択肢": choices(["<img src='a.png'>", "<img src='b.png'>"]),
            "画像つきの選択肢": choices(["青<img src='a.png'>", "赤"]),
            "小問が2つ": two.replace('</ul>', '<li>(3): 緑<input type="radio" name="ans2" id="choice1_0"></li></ul>'),
            "選択と記述": two.replace("</ul>", '</ul><textarea name="reason"></textarea>'),
            "答えの欄がない": "",
        }.items():
            with self.subTest(name):
                q = parse_question(question_html(1, 1, Q1, "問", area))
                self.assertEqual((q["type"], q["options"], q["answer"], q["_inputs"]), ("未対応", [], None, {}))

    def test_question_image_is_reported_and_missing_text_is_an_error(self):
        self.assertEqual(parse_question(question_html(1, 1, Q1, "<img src='x.png'>", choices(["青", "赤"])))["images"], 1)
        for html in (question_html(1, 1, Q1, "", choices(["青", "赤"])), question_html(1, 1, "", "問", choices(["青", "赤"])),
                     question_html("-", "-", Q1, "問", choices(["青", "赤"])), "<html></html>",
                     # 1画面に2問あるテストは扱わない
                     question_html(1, 1, Q1, "問", choices(["青", "赤"]) + "</div><div class='testProbVox'>もう1問")):
            with self.subTest(html[-60:]), self.assertRaises(PortalError):
                parse_question(html)

    def test_review_and_screens(self):
        html = review_html([(Q1, True), (Q2, False)])
        self.assertEqual(parse_review(html), [{"no": 1, "question_id": Q1, "answered": True},
                                              {"no": 2, "question_id": Q2, "answered": False}])
        with self.assertRaises(PortalError):
            parse_review("<html><form id='chkl_form'></form></html>")
        self.assertEqual([screen_of(x) for x in (start_html(), question_html(1, 1, Q1, "問", ""), html, "<html></html>")],
                         ["star_form", "quee_form", "chkl_form", None])


class FakeQuiz:
    """Ku-LMS のテストのまねをするページ。選んだ答えは、次の画面に移ったときに保存される。"""

    def __init__(self, status="未実施", saved=None, areas=None, dialogs=("テストを提出してよろしいですか？",), **start):
        self.url = "https://example.invalid/lms"
        self.questions = {Q1: ("空の色は？", ["青", "赤"]), Q2: ("草の色は？", ["緑", "黒", "白"])}
        self.areas = areas or {}  # question_id → 答えの欄の HTML(未対応の問題用)
        self.saved, self.status, self.start, self.dialogs = dict(saved or {}), status, start, dialogs
        self.chosen, self.at, self.log, self.html, self.handler = {}, None, [], "", None
        self.resume_at = Q1       # 「テスト開始」で最初に出る問題
        self.lose_answers = self.stay = self.accept_but_ignore = False
        self.fail_on = None       # この呼び出しで通信が切れる

    # ---- 画面
    def start_page(self):
        return start_html(status=self.status, **self.start)

    def show(self, qid):
        self.at, self.chosen = qid, {}
        text, labels = self.questions[qid]
        ids = list(self.questions)
        self.html = question_html(ids.index(qid) + 1, len(ids), qid, text,
                                  self.areas.get(qid) or choices(labels, self.saved.get(qid)))

    def save(self):
        if self.at and self.chosen and not self.lose_answers:
            self.saved.update(self.chosen)

    # ---- Playwright の Page のまね
    async def evaluate(self, script, arg=None):
        if script == quiz.STAMP_JS:
            return None
        self.log.append(script if arg is None else ("click", arg))
        assert len(self.log) < 100, "同じ操作を繰り返しています"
        if self.fail_on and self.fail_on in script:
            raise RuntimeError("通信が切れました")
        ids = list(self.questions)
        if arg is not None:
            self.chosen = {self.at: self.questions[self.at][1][int(arg.rsplit("_", 1)[1])]}
        elif script == "formStart()":
            self.status = "実施中"
            self.show(self.resume_at)
        elif script == "formNext()":
            self.save()
            self.show(self.at if self.stay else ids[ids.index(self.at) + 1])
        elif script == "formReview()":
            self.save()
            self.at = None
            self.html = review_html([(q, q in self.saved) for q in ids])
        elif m := re.fullmatch(r"formTstJissi\('(\w+)'\)", script):
            self.show(m[1])
        elif script == "formPresent()":
            for message in self.dialogs:
                dialog = SimpleNamespace(message=message, accept=AsyncMock(), dismiss=AsyncMock())
                await self.handler(dialog)
                if not dialog.accept.await_count:
                    return
                if not self.accept_but_ignore:
                    self.status = "実施済"
            self.html = "<html><div id='cs_content'>テストの結果の画面</div></html>"
        else:
            raise AssertionError(script)

    def locator(self, selector):
        number = int(re.search(r"_(\d+)'", selector)[1])
        return SimpleNamespace(is_checked=AsyncMock(return_value=self.chosen == {self.at: self.questions[self.at][1][number]}))

    def on(self, event, handler):
        self.handler = handler

    def remove_listener(self, event, handler):
        self.handler = None

    @asynccontextmanager
    async def _navigation(self):
        yield

    def expect_navigation(self, **kwargs):
        return self._navigation()

    @property
    def submitted(self):
        return "formPresent()" in self.log


class QuizBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for p in (patch.object(quiz, "VERIFY_WAIT_S", 0), patch.object(quiz, "now_jst", return_value=datetime(2030, 12, 7, 9)),
                  patch.dict(server._pending, clear=True), patch.dict(server._committed, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def make(self, **kwargs):
        self.page = page = FakeQuiz(**kwargs)
        portal = Portal()
        portal._logged_out = AsyncMock(return_value=False)
        portal._start = AsyncMock(side_effect=AssertionError("ブラウザを開こうとしました"))
        portal._content = AsyncMock(side_effect=lambda p: p.html)
        lm = Lms(portal)
        lm._open_material = AsyncMock(side_effect=lambda *a, **k: (page, page.start_page(), "03"))
        lm._resolve_course = AsyncMock(return_value={"course_id": "KOG1"})
        lm._course_page = AsyncMock(side_effect=lambda info: {
            "lessons": [{"materials": [{"material_id": "TES0", "status": "実施済"}, {"material_id": MID, "status": page.status}]}]})
        p = patch.object(server, "quiz", Quiz(lm))
        p.start()
        self.addCleanup(p.stop)
        self.lms = lm
        return page


class StartTest(QuizBase):
    async def test_the_first_call_only_reads_and_the_token_starts(self):
        page = self.make()
        preview = await server.start_lms_quiz(MID, "架空の講義")
        self.assertEqual((page.log, page.status, preview["status"], preview["quiz"]["retake"]), ([], "未実施", "preview", "許可しない"))
        self.assertIn("1回だけ", preview["warnings"][0])
        self.assertNotIn("_pinned", preview)
        self.assertEqual(self.lms._open_material.await_args.kwargs, {"browser": True, "kinds": ("03",)})
        result = await server.start_lms_quiz(MID, "架空の講義", confirm_token=preview["confirm_token"])
        self.assertEqual((result["status"], result["quiz"]["status"], result["unanswered"]), ("実施中", "実施中", [Q1, Q2]))
        self.assertEqual(result["questions"], [
            {"no": 1, "question_id": Q1, "points": 5, "question": "空の色は？", "type": "選択", "options": ["青", "赤"],
             "answer": None, "answered": False},
            {"no": 2, "question_id": Q2, "points": 5, "question": "草の色は？", "type": "選択", "options": ["緑", "黒", "白"],
             "answer": None, "answered": False}])
        self.assertEqual(page.log, ["formStart()", "formNext()", "formReview()"])

    async def test_a_quiz_in_progress_is_read_without_a_token(self):
        page = self.make(status="実施中", saved={Q1: "赤"})
        for _ in range(2):
            result = await server.start_lms_quiz(MID)
            self.assertEqual((result["status"], [q["answer"] for q in result["questions"]], result["unanswered"]),
                             ("実施中", ["赤", None], [Q2]))
            self.assertNotIn("confirm_token", result)
        self.assertEqual(page.saved, {Q1: "赤"})

    async def test_resuming_in_the_middle_goes_back_to_the_first_question(self):
        page = self.make(status="実施中", saved={Q1: "赤"})
        page.resume_at = Q2
        result = await server.start_lms_quiz(MID)
        self.assertEqual([q["no"] for q in result["questions"]], [1, 2])

    async def test_changed_conditions_stop_before_starting(self):
        page = self.make()
        preview = await server.start_lms_quiz(MID)
        page.start = {"limit": "10分"}
        with self.assertRaises(NotSent) as e:
            await server.start_lms_quiz(MID, confirm_token=preview["confirm_token"])
        self.assertIn("変わっています", str(e.exception))
        self.assertEqual((page.log, page.status), ([], "未実施"))
        self.assertIn("10分", (await server.start_lms_quiz(MID))["warnings"][0])  # すぐ確認からやり直せる

    async def test_finished_or_closed_quizzes_are_not_opened(self):
        for kwargs, message in (({"status": "実施済"}, "結果は Ku-LMS の画面で"), ({"button": False}, "始められない状態"),
                                ({"status": "見たことのない状況"}, "始められない状態")):
            with self.subTest(kwargs):
                page = self.make(**kwargs)
                with self.assertRaisesRegex(PortalError, message):
                    await server.start_lms_quiz(MID)
                self.assertEqual(page.log, [])

    async def test_unreadable_limit_never_starts_even_with_a_token(self):
        page = self.make()
        preview = await server.start_lms_quiz(MID)
        page.start = {"limit": ""}
        with self.assertRaisesRegex(NotSent, "制限時間"):
            await server.start_lms_quiz(MID, confirm_token=preview["confirm_token"])
        with self.assertRaisesRegex(PortalError, "制限時間"):
            await server.start_lms_quiz(MID)
        self.assertEqual((page.log, page.status, server._pending), ([], "未実施", {}))

    async def test_quiz_above_supported_size_does_not_start(self):
        page = self.make(count=quiz.MAX_QUESTIONS + 1)
        with self.assertRaisesRegex(PortalError, "問を超える"):
            await server.start_lms_quiz(MID)
        self.assertEqual((page.log, server._pending), ([], {}))

    async def test_a_failure_after_starting_says_it_may_have_started(self):
        page = self.make()
        page.fail_on = "formNext"
        preview = await server.start_lms_quiz(MID)
        with self.assertRaises(PortalError) as e:
            await server.start_lms_quiz(MID, confirm_token=preview["confirm_token"])
        self.assertNotIsInstance(e.exception, NotSent)
        self.assertIn("「実施中」になっている可能性", str(e.exception))
        page.fail_on = None
        self.assertEqual((await server.start_lms_quiz(MID))["status"], "実施中")

    async def test_warnings(self):
        self.make(limit="30分", retake="許可する", period="2030/11/01 (金) 08:30 から 2030/11/20 (水) 23:59 まで")
        warnings = (await server.start_lms_quiz(MID))["warnings"]
        self.assertEqual([any(x in w for w in warnings) for x in ("終わりを過ぎて", "制限時間があります(30分)", "1回だけ")],
                         [True, True, False])


class AnswerTest(QuizBase):
    async def test_answers_are_saved_and_read_back_but_never_submitted(self):
        page = self.make(status="実施中", saved={Q1: "赤"})
        result = await server.answer_lms_quiz(MID, {Q2: "黒"})
        self.assertEqual((result["saved"], result["errors"], result["unanswered"], result["submitted"]), ([Q2], {}, [], False))
        self.assertEqual([q["answer"] for q in result["questions"]], ["赤", "黒"])  # 渡していない問題の答えは変わらない
        self.assertEqual((page.saved, page.status), ({Q1: "赤", Q2: "黒"}, "実施中"))
        await server.answer_lms_quiz(MID, {Q1: "青"})  # 変えられる
        self.assertEqual(page.saved, {Q1: "青", Q2: "黒"})
        self.assertFalse(page.submitted)

    async def test_wrong_ids_and_options_are_reported_and_nothing_else_is_chosen(self):
        page = self.make(status="実施中")
        result = await server.answer_lms_quiz(MID, {Q1: "黄", Q2: " 緑 ", Q3: "青"})
        self.assertEqual((result["saved"], set(result["errors"]), page.saved), ([Q2], {Q1, Q3}, {Q2: "緑"}))
        self.assertIn("青 / 赤", result["errors"][Q1])
        self.assertEqual(result["unanswered"], [Q1])

    async def test_an_option_number_is_not_taken_as_an_answer(self):
        page = self.make(status="実施中")
        result = await server.answer_lms_quiz(MID, {Q1: "1"})
        self.assertEqual((result["saved"], page.saved), ([], {}))

    async def test_an_answer_that_was_not_saved_is_an_error(self):
        page = self.make(status="実施中")
        page.lose_answers = True
        result = await server.answer_lms_quiz(MID, {Q1: "青"})
        self.assertEqual((result["saved"], list(result["errors"])), ([], [Q1]))

    async def test_unsupported_questions_are_left_alone(self):
        page = self.make(status="実施中", areas={Q1: '<div class="testAnsVox"><textarea name="a"></textarea></div>'})
        result = await server.answer_lms_quiz(MID, {Q1: "青", Q2: "緑"})
        self.assertEqual((result["saved"], list(result["errors"]), page.saved), ([Q2], [Q1], {Q2: "緑"}))
        self.assertIn("このツールで答えられない形", result["errors"][Q1])

    async def test_a_quiz_that_was_not_started_is_not_started_by_answering(self):
        page = self.make()
        for call in (server.answer_lms_quiz(MID, {Q1: "青"}), server.submit_lms_quiz(MID)):
            with self.assertRaises(PortalError) as e:
                await call
            self.assertIn("start_lms_quiz", str(e.exception))
        self.assertEqual((page.log, page.status), ([], "未実施"))

    async def test_no_answers_is_an_error_before_opening_anything(self):
        page = self.make(status="実施中")
        with self.assertRaises(ToolError):
            await server.answer_lms_quiz(MID, {})
        self.assertEqual(page.log, [])

    async def test_not_advancing_stops_instead_of_answering_the_wrong_question(self):
        page = self.make(status="実施中")
        page.stay = True
        with self.assertRaises(PortalError) as e:
            await server.answer_lms_quiz(MID, {Q2: "緑"})
        self.assertIn("次の問題に進めませんでした", str(e.exception))
        self.assertEqual(page.saved, {})


class SubmitTest(QuizBase):
    FULL = {Q1: "赤", Q2: "黒"}

    async def run_both(self):
        before = self.page.log.count("formPresent()")
        preview = await server.submit_lms_quiz(MID, "架空の講義")
        self.assertEqual(self.page.log.count("formPresent()"), before)  # 確認では提出しない
        self.assertNotIn("_pinned", preview)
        return preview, await server.submit_lms_quiz(MID, "架空の講義", confirm_token=preview["confirm_token"])

    async def test_the_saved_answers_are_shown_and_then_submitted_once(self):
        page = self.make(status="実施中", saved=self.FULL)
        preview, result = await self.run_both()
        self.assertEqual([(a["no"], a["answer"], a["answered"]) for a in preview["answers"]], [(1, "赤", True), (2, "黒", True)])
        self.assertEqual(preview["warnings"], ["提出した後は、答えを変えられません(再受験: 許可しない)。"])
        self.assertEqual((result["status"], result["submitted"], result["status_after"], result["page_text"]),
                         ("submitted", True, "実施済", "テストの結果の画面"))
        self.assertEqual((preview["quiz"]["status"], "status" in result["quiz"], "warnings" in result), ("実施中", False, False))
        self.assertEqual(page.log.count("formPresent()"), 1)
        with self.assertRaises(ToolError):  # 同じ token は2回使えない
            await server.submit_lms_quiz(MID, "架空の講義", confirm_token=preview["confirm_token"])
        self.assertEqual(page.log.count("formPresent()"), 1)

    async def test_unanswered_and_unreadable_questions_are_warned(self):
        page = self.make(status="実施中", saved={Q1: "赤"}, areas={Q1: '<div class="testAnsVox"><textarea name="a"></textarea></div>'})
        result = await server.submit_lms_quiz(MID)
        warnings = " ".join(result["warnings"])
        self.assertIn("答えていない問題があります(No.2)", warnings)
        self.assertIn("No.1 の答えはこのツールでは読めません", warnings)
        self.assertEqual((result["status"], result["submitted"]), ("blocked", False))
        self.assertNotIn("confirm_token", result)
        self.assertEqual(server._pending, {})
        self.assertFalse(page.submitted)

    async def test_unreadable_answer_blocks_an_existing_token(self):
        page = self.make(status="実施中", saved=self.FULL)
        preview = await server.submit_lms_quiz(MID)
        page.areas[Q1] = '<div class="testAnsVox"><textarea name="a">変更</textarea></div>'
        with self.assertRaisesRegex(NotSent, "照合できない"):
            await server.submit_lms_quiz(MID, confirm_token=preview["confirm_token"])
        self.assertFalse(page.submitted)
        self.assertEqual((server._pending, server._committed), ({}, {}))

    async def test_answer_marked_saved_but_no_readable_selection(self):
        page = self.make(status="実施中", saved={Q1: "消えた選択肢"})
        result = await server.submit_lms_quiz(MID)
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("confirm_token", result)
        self.assertFalse(page.submitted)

    async def test_changed_questions_options_and_conditions_stop_submission(self):
        for change in ({"question": ("違う問題", ["青", "赤"])}, {"question": ("空の色は？", ["黒", "赤"])},
                       {"retake": "許可する"}, {"limit": "3分"}, {"period": "2030/12/15 12:00"}, {"count": 3}):
            with self.subTest(change=change):
                page = self.make(status="実施中", saved=self.FULL)
                preview = await server.submit_lms_quiz(MID)
                if "question" in change:
                    page.questions[Q1] = change["question"]
                else:
                    page.start.update(change)
                with self.assertRaises(NotSent):
                    await server.submit_lms_quiz(MID, confirm_token=preview["confirm_token"])
                self.assertFalse(page.submitted)
                self.assertEqual((server._pending, server._committed), ({}, {}))

    async def test_reordered_questions_and_options_are_still_the_same(self):
        page = self.make(status="実施中", saved=self.FULL)
        preview = await server.submit_lms_quiz(MID)
        page.questions[Q1][1].reverse()
        page.questions = dict(reversed(list(page.questions.items())))
        page.resume_at = Q2
        result = await server.submit_lms_quiz(MID, confirm_token=preview["confirm_token"])
        self.assertTrue(result["submitted"])
        self.assertEqual(page.log.count("formPresent()"), 1)

    async def test_an_answer_changed_after_the_preview_stops_the_submission(self):
        page = self.make(status="実施中", saved=self.FULL)
        for changed in ({Q1: "青", Q2: "黒"}, {Q1: "赤"}):
            with self.subTest(changed):
                page.saved = dict(self.FULL)
                preview = await server.submit_lms_quiz(MID)
                page.saved = changed
                with self.assertRaises(NotSent) as e:
                    await server.submit_lms_quiz(MID, confirm_token=preview["confirm_token"])
                self.assertIn("変わったため", str(e.exception))
        self.assertFalse(page.submitted)

    async def test_an_unexpected_dialog_is_dismissed(self):
        page = self.make(status="実施中", saved=self.FULL, dialogs=("未解答の問題があります。続けますか？",))
        with self.assertRaises(NotSent) as e:
            await self.run_both()
        self.assertIn("未解答の問題があります", str(e.exception))
        self.assertEqual(page.status, "実施中")
        self.assertIn("confirm_token", await server.submit_lms_quiz(MID, "架空の講義"))  # すぐ確認からやり直せる

    async def test_a_second_dialog_after_accepting_is_not_reported_as_not_sent(self):
        self.make(status="実施中", saved=self.FULL, dialogs=("テストを提出してよろしいですか？", "提出しました。"))
        _, result = await self.run_both()
        self.assertTrue(result["submitted"])

    async def test_still_in_progress_means_not_accepted_and_can_be_retried(self):
        page = self.make(status="実施中", saved=self.FULL)
        page.accept_but_ignore = True
        _, result = await self.run_both()
        self.assertEqual((result["status"], result["submitted"], result["status_after"]), ("not_accepted", False, "実施中"))
        self.assertEqual(self.lms._course_page.await_count, 2)  # 反映の遅れを考えて、もう1回だけ見る
        page.accept_but_ignore = False
        self.assertTrue((await self.run_both())[1]["submitted"])

    async def test_an_unknown_result_is_never_called_submitted(self):
        for reason in ("読めない", "一覧にない", "知らない状況"):
            with self.subTest(reason):
                self.make(status="実施中", saved=self.FULL)
                self.lms._course_page.side_effect = {
                    "読めない": PortalError("通信エラー"), "一覧にない": lambda info: {"lessons": []},
                    "知らない状況": lambda info: {"lessons": [{"materials": [{"material_id": MID, "status": "未実施"}]}]}}[reason]
                server._committed.clear()
                preview, result = await self.run_both()
                self.assertEqual((result["status"], result["submitted"]), ("sent_unverified", None))
                with self.assertRaises(ToolError):  # 二重に提出しないよう、しばらく止める
                    await server.submit_lms_quiz(MID, "架空の講義")

    async def test_a_failure_while_sending_is_not_called_not_sent(self):
        page = self.make(status="実施中", saved=self.FULL)
        page.fail_on = "formPresent"
        with self.assertRaises(PortalError) as e:
            await self.run_both()
        self.assertNotIsInstance(e.exception, NotSent)
        self.assertIsNone(page.handler)  # ダイアログの受け答えを残さない

    async def test_cached_screens_are_dropped(self):
        self.make(status="実施中", saved=self.FULL)
        self.lms._pages["KOG1"], self.lms._assignments_cache = object(), object()
        await server.submit_lms_quiz(MID)
        self.assertEqual((dict(self.lms._pages), self.lms._assignments_cache), ({}, None))


if __name__ == "__main__":
    unittest.main()
