"""Offline tests for answering course evaluations (synthetic HTML, no personal data, no browser).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from kuport import evaluation as ev
from kuport import parsers
from kuport.portal import PortalError

SURVEY = "2030年度　4Q後期授業アンケート"
SCALE = ["そう思う", "ややそう思う", "あまりそうは思わない", "まったくそうは思わない"]


def list_html(status="未回答", code="A0000001", survey=SURVEY):
    return f"""<form id="funcForm"><h3 class="ui-accordion-header">回答対象授業評価</h3>
    <div class="ui-accordion-content"><table><tbody><tr><td class="tableTitlteLeft">{survey}</td>
    <td class="tableTitlteRight"><label>回答期間</label><label>：</label><span>2030/12/16(月) 10:00</span>～<span>2031/01/25(土) 23:59</span></td>
    </tr></tbody></table><table class="tabelPanel"><tbody><tr><td><table><thead><tr><th>授業科目</th><th>開講曜日</th>
    <th>担当教員</th><th>回答状況</th></tr></thead><tbody id="funcForm:x:0:ansTaishoList_data">
    <tr><td><a id="l0">{code} 架空の授業 [対面]</a></td><td>月1</td><td>架空 教員</td><td><span>{status}</span></td></tr>
    </tbody></table></td></tr></tbody></table></div></form>"""


def radio_row(i, text, options=SCALE, required=True, checked=None, extra=""):
    cells = "".join(
        f'<td><input type="radio" name="q{i}" id="q{i}:{n}" value="{n + 1}"{" checked" if checked == n else ""}></td>'
        f'<td><label for="q{i}:{n}">{o}</label></td>' for n, o in enumerate(options))
    sign = '<span class="sign hissu">選択必須</span>' if required else ""
    return f'<tr data-ri="{i}"><td><div class="fr-box">{text}</div>{sign}<table><tbody><tr>{cells}</tr></tbody></table>{extra}</td></tr>'


def text_row(i, text="自由記述欄", value="", limit=20):
    return (f'<tr data-ri="{i}"><td><div class="fr-box">{text}</div>'
            f'<textarea placeholder="{limit}文字以内で記入をお願いします。">{value}</textarea></td></tr>')


def form_html(*rows):
    return f"""<form id="funcForm"><table><tr><td class="ansHeaderColLeft"><label class="ansEndDatetime">回答期限</label>
    <span class="ansEndDatetime">2031/01/25(土) 23:59</span></td><td class="ansHeaderColRight">
    <span class="jugyo">A0000001 架空の授業 [対面]</span><span class="jugyo">（架空 教員）</span></td></tr></table>
    <span class="ansHeaderTitle">{SURVEY}</span>
    <table><tbody id="funcForm:ansQuestList_data">{"".join(rows)}</tbody></table></form>"""


def sample(**kwargs):
    return ev.parse_form(form_html(radio_row(0, "目標設定", **kwargs), text_row(1)))


class ParseTest(unittest.TestCase):
    def test_pending(self):
        data = ev.parse_pending(list_html())
        self.assertEqual(data["unanswered"], 1)
        self.assertEqual(data["surveys"][0]["answer_period"], "2030/12/16(月) 10:00 ～ 2031/01/25(土) 23:59")
        self.assertEqual(data["surveys"][0]["courses"], [
            {"code": "A0000001", "name": "架空の授業 [対面]", "schedule": "月1", "teachers": "架空 教員", "status": "未回答"}])

    def test_pending_empty(self):
        self.assertNotIn("note", ev.parse_pending('<form id="funcForm">対象データが存在しません</form>'))
        self.assertIn("note", ev.parse_pending('<form id="funcForm">別の画面</form>'))

    def test_nested_table_rows_are_not_doubled(self):
        self.assertEqual(parsers.parse_simple_list(list_html())["count"], 1)

    def test_form(self):
        form = sample(checked=1)
        self.assertEqual((form["code"], form["teachers"], form["deadline"]), ("A0000001", "架空 教員", "2031/01/25(土) 23:59"))
        first, second = form["questions"]
        self.assertEqual((first["no"], first["type"], first["required"], first["options"], first["current"]),
                         (1, "選択", True, SCALE, "ややそう思う"))
        self.assertEqual((second["type"], second["required"], second["max_length"], second["current"]), ("記述", False, 20, None))

    def test_unknown_inputs_are_unsupported(self):
        self.assertEqual(sample(extra='<input type="checkbox">')["questions"][0]["type"], "未対応")
        self.assertEqual(sample(extra="<select></select>")["questions"][0]["type"], "未対応")
        self.assertEqual(sample(extra="<textarea readonly></textarea>")["questions"][0]["type"], "未対応")
        self.assertEqual(sample(options=["同じ", "同じ"])["questions"][0]["type"], "未対応")


class PlanTest(unittest.TestCase):
    def answers(self, form, answers):
        return [p["answer"] for p in ev.plan_answers(form, answers)]

    def test_matches_number_and_option_spelling(self):
        self.assertEqual(self.answers(sample(), {"1": "そう思う"}), ["そう思う", None])
        self.assertEqual(self.answers(sample(), {"問１": " やや そう思う ", "Q2": "良い\r\n授業"}), ["ややそう思う", "良い\n授業"])

    def test_keeps_saved_answer_only_when_not_given(self):
        self.assertEqual(self.answers(sample(checked=0), {}), ["そう思う", None])
        self.assertEqual(self.answers(sample(checked=0), {"1": "ややそう思う"}), ["ややそう思う", None])

    def test_saved_text_is_normalized(self):
        def saved(value):
            return ev.parse_form(form_html(text_row(0, value=value)))["questions"][0]["current"]
        self.assertEqual(saved("一行目\r\n二行目"), "一行目\n二行目")
        self.assertIsNone(saved("  \n "))

    def test_rejects_bad_answers(self):
        for answers, word in [
            ({}, "必須"), ({"1": "思う"}, "選択肢"), ({"1": ""}, "選択肢"), ({"1": "そう思う", "3": "x"}, "ありません"),
            ({"1": "そう思う", "０１": "ややそう思う"}, "2回"), ({"1": "そう思う", "2": "あ" * 21}, "文字以内"),
            ({"1": "そう思う", "2": "\n".join("あ" * 10)}, "文字以内"),
        ]:
            with self.subTest(answers=answers), self.assertRaisesRegex(PortalError, word):
                ev.plan_answers(sample(), answers)

    def test_limit_boundary(self):
        self.assertEqual(self.answers(sample(), {"1": "そう思う", "2": "あ" * 20})[1], "あ" * 20)

    def test_unsupported_question_stops_even_if_optional(self):
        for required in (True, False):
            with self.subTest(required=required), self.assertRaisesRegex(PortalError, "対応していない"):
                ev.plan_answers(sample(extra='<input type="checkbox">', required=required), {})

    def test_length_counts_like_the_browser(self):
        self.assertEqual((ev._length("a\nb"), ev._length("😀")), (4, 2))


class FakePortal:
    def __init__(self, status_after):
        self.status_after = status_after
        self._goto_top = AsyncMock()
        self._grades_step = AsyncMock()

    async def _content(self, page):
        return list_html(self.status_after) if self.status_after else '<form id="funcForm"></form>'

    async def _run(self, op):
        return await op()

    _run_once = _run


class SubmitTest(unittest.TestCase):
    ANSWERS = {"1": "そう思う"}

    def submit(self, status_after="回答済", form=None, expected=None, commit=True, before="未回答", failed=(), fill=None):
        target = ev.CourseEvaluation(FakePortal(status_after))

        async def press(page, state):
            state["pressed"] = True
            return {"failed": list(failed), "messages": []}

        self.press = AsyncMock(side_effect=press)
        with patch.object(target, "_open_form", AsyncMock(return_value=(None, form or sample(), before))), \
                patch.object(target, "_fill", AsyncMock(side_effect=fill)), \
                patch.object(target, "_press_answer", self.press), patch.object(ev, "VERIFY_WAIT_S", 0):
            return asyncio.run(target.submit("A0000001", None, self.ANSWERS, commit=commit, expected=expected))

    def preview(self, **kwargs):
        return self.submit(commit=False, **kwargs)["_pinned"]

    def test_preview_does_not_press(self):
        self.assertNotIn("submitted", self.submit(commit=False))
        self.press.assert_not_awaited()

    def test_commit_verifies_status(self):
        result = self.submit(expected=self.preview())
        self.assertTrue(result["submitted"])
        self.assertEqual(result["status"], "回答済")

    def test_failure_before_press_is_not_sent(self):
        with self.assertRaises(ev.NotSent):
            self.submit(expected=self.preview(), form=sample(options=list(reversed(SCALE))))
        self.press.assert_not_awaited()
        with self.assertRaises(ev.NotSent):
            self.submit(expected=self.preview(), fill=PortalError("x"))
        self.press.assert_not_awaited()

    def test_anything_unclear_after_press_is_not_success(self):
        for after, before, failed, word in [
            ("未回答", "未回答", (), "まだ「未回答」"), (None, "未回答", (), "確認できません"),
            ("一時保存", "未回答", (), "確認できません"), ("回答済", "回答済", (), "確認できません"),
            ("回答済", "未回答", ("validationFailed",), "確認できません"),
        ]:
            with self.subTest(after=after, before=before, failed=failed):
                with self.assertRaisesRegex(PortalError, word) as caught:
                    self.submit(status_after=after, expected=self.preview(before=before), before=before, failed=failed)
                self.assertNotIsInstance(caught.exception, ev.NotSent)

    def test_failed_marks_in_response(self):
        find = lambda text: [m[1] for m in ev.FAILED_RE.finditer(text)]
        self.assertEqual(find('{"validationFailed":true}'), ["validationFailed"])
        self.assertEqual(find('{"warningFlg":"true"}'), ["warningFlg"])
        self.assertEqual(find('{"exceptionFlg":false}'), [])


if __name__ == "__main__":
    unittest.main()
