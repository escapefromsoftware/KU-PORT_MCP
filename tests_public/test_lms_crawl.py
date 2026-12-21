"""Offline tests for building the Ku-LMS assignment list from course pages (no personal data, no browser).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from kuport import handbook, lms
from kuport.lms import Lms, active_quarters, course_assignments, pick_courses
from kuport.portal import LoginRequired, PortalError

# 2026年度授業日程表の、クォーターに関係する行だけ(PDF から抜き出した文字の並びのまま)
CALENDAR_2026 = """\
12 13 14 15 16 17 18 7 1Q・前期　授業開始 11 12 13 14 15 16 17 22～28 学期末筆記試験
1 2 1 2 3 4 5 6 7 3 3Q科目成績発表（随時更新）
10 11 12 13 14 15 16 16 プレ八王子祭 15 16 17 18 19 20 21 5 4Q　授業開始
7 8 9 10 11 12 13 4 1Q科目成績発表（随時更新） 6 7 8 9 10 11 12
21 22 23 24 25 26 27 8 2Q　授業開始 20 21 22 23 24 25 26 22～1/13 学期末筆記試験
1 2 3 4 5 2 2Q前期科目成績発表（随時更新） 1 2 3 4 5 6 1 4Q後期科目成績発表（随時更新）
27※ 28 29 30 7 3Q・後期　授業開始 28 29 30 31
"""
DATES_2026 = {
    1: {"start": "2026-04-07", "end": "2026-06-04"},
    2: {"start": "2026-06-08", "end": "2026-09-02"},
    3: {"start": "2026-09-07", "end": "2026-11-03"},
    4: {"start": "2026-11-05", "end": "2027-03-01"},
}


def course(cid, term, day="月", period="2限"):
    return {"course_id": cid, "name": f"講義{cid}", "term": term, "day": day, "period": period, "teacher": "先生"}


def page_with(mid, until, status="未提出"):
    return (
        '<table class="lms-corscoll-table">'
        '<tr class="accordionHeader"><td>第1回</td><td>-</td><td>-</td><td>-</td></tr>'
        '<tr class="kyozaiHidden"><td><table><tr>'
        f'<td class="kyozaititleCell" id="{mid}"><i title="レポート"></i>'
        f'<a onclick="kyozaiTitleLink(\'{mid}\', \'02\')">課題</a></td>'
        f'<td>{until}</td><td>{status}</td>'
        '</tr></table></td></tr></table>'
    )


class QuarterDatesTest(unittest.TestCase):
    def test_parses_starts_and_results(self):
        self.assertEqual(handbook.parse_quarter_dates(CALENDAR_2026, 2026), DATES_2026)

    def test_without_results_ends_before_next_start(self):
        text = "\n".join(line for line in CALENDAR_2026.splitlines() if "成績発表" not in line)
        dates = handbook.parse_quarter_dates(text, 2026)
        self.assertEqual(dates[1], {"start": "2026-04-07", "end": "2026-06-07"})
        self.assertEqual(dates[4], {"start": "2026-11-05", "end": "2027-03-31"})

    def test_missing_start_or_bad_order_is_none(self):
        self.assertIsNone(handbook.parse_quarter_dates(CALENDAR_2026.replace("2Q　授業開始", ""), 2026))
        self.assertIsNone(handbook.parse_quarter_dates(CALENDAR_2026.replace("8 2Q　授業開始", "1 2Q　授業開始"), 2026))  # 1Q の成績発表(6/4)より前

    def test_results_accept_middle_dot(self):
        text = CALENDAR_2026.replace("2Q前期科目成績発表", "2Q・前期科目成績発表").replace(
            "4Q後期科目成績発表", "4Q・後期科目成績発表"
        )
        self.assertEqual(handbook.parse_quarter_dates(text, 2026), DATES_2026)

    def test_quarter_dates_corrupt_cache_and_negative_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            bad = cache_dir / "quarters_2026.json"
            bad.write_text('["not-a-dict"]', encoding="utf-8")
            with patch.object(handbook, "CACHE_DIR", cache_dir), \
                    patch.object(handbook, "_QUARTER_CACHE", {}), \
                    patch.object(handbook, "list_handbooks", AsyncMock(side_effect=PortalError("未公開"))) as mock_list:
                self.assertIsNone(asyncio.run(handbook.quarter_dates(2026)))
                self.assertFalse(bad.exists())
                # 失敗結果をメモリキャッシュしているので、連続呼び出しで大学サイトへ再取得しない
                self.assertIsNone(asyncio.run(handbook.quarter_dates(2026)))
                self.assertEqual(mock_list.await_count, 1)


class ActiveQuarterTest(unittest.TestCase):
    def test_calendar_boundaries(self):
        cases = {
            date(2026, 4, 1): {1},        # 授業開始(4/7)の前でも新年度の 1Q
            date(2026, 6, 3): {1, 2},     # 1Q の試験中。2Q も2週間前から
            date(2026, 8, 20): {2},       # 夏休み。2Q・前期の成績発表(9/2)まで
            date(2026, 9, 2): {2, 3},
            date(2026, 11, 2): {3, 4},    # 3Q の試験中
            date(2026, 12, 7): {4},
            date(2027, 3, 15): set(),     # 4Q の成績発表のあと
        }
        for day, expected in cases.items():
            self.assertEqual(active_quarters(DATES_2026, day), expected, day)

    def test_pick_courses(self):
        courses = [course("A", "4Q"), course("B", "後期"), course("C", "3Q"), course("D", "前期"),
                   course("E", "その他", "その他", None), course("F", "通年"), course("G", "1Q"),
                   {**course(None, "4Q"), "course_id": None}]
        opened, skipped = pick_courses(courses, {4}, keep={"D"})
        self.assertEqual([c["course_id"] for c in opened], ["A", "B", "D", "E", "F"])
        self.assertEqual([c["course_id"] for c in skipped], ["C", "G"])
        opened, skipped = pick_courses(courses, None, keep=set())
        self.assertEqual(len(opened), 7)
        self.assertEqual(skipped, [])

    def test_deduplicates_multi_slot_course_id(self):
        courses = [course("A", "4Q", "月", "2限"), course("A", "4Q", "木", "2限"), course("C", "3Q")]
        opened, skipped = pick_courses(courses, {4}, keep=set())
        self.assertEqual([c["course_id"] for c in opened], ["A"])
        self.assertEqual([c["course_id"] for c in skipped], ["C"])
        self.assertEqual(Lms.find_course(courses, "A")["course_id"], "A")
        self.assertEqual(Lms.find_course(courses, "講義A")["course_id"], "A")


class CourseAssignmentsTest(unittest.TestCase):
    def test_filters_and_matches_assignment_list_format(self):
        page = {"lessons": [{"materials": [
            {"material_id": "REP1", "kind": "レポート", "title": "第1回", "until": "2026/12/08 24:00", "status": "未提出"},
            {"material_id": "ENQ1", "kind": "アンケート", "title": "授業アンケート", "until": None, "status": "未回答"},
            {"material_id": "TES1", "kind": "テスト", "title": "小テスト", "until": "2026/12/01 23:59", "status": "実施済"},
            {"material_id": "REP2", "kind": "レポート", "title": "古い", "until": "公開終了", "status": "未提出"},
            {"material_id": "SRY1", "kind": "資料", "title": "資料", "until": None, "status": "未参照"},
        ]}]}
        items = course_assignments(page, course("A", "4Q"))
        self.assertEqual([it["material_id"] for it in items], ["REP1", "ENQ1"])
        self.assertEqual(items[0]["deadline"], "2026-12-09T00:00")
        self.assertEqual(items[0]["deadline_text"], "2026/12/08 (火) 24:00")
        self.assertEqual((items[0]["slot"], items[0]["material_type"]), ("月2", "02"))
        self.assertEqual((items[1]["deadline"], items[1]["material_type"]), (None, "04"))
        other = course_assignments(page, course("E", "その他", "その他", "通年"))
        self.assertEqual(other[0]["slot"], "")
        self.assertEqual(lms.MATERIAL_TYPES["04"], "アンケート")
        bad_date_page = {"lessons": [{"materials": [
            {"material_id": "REP9", "kind": "レポート", "title": "不正日付", "until": "2026/02/30 23:59", "status": "未提出"},
        ]}]}
        bad_items = course_assignments(bad_date_page, course("A", "4Q"))
        self.assertEqual(len(bad_items), 1)
        self.assertIsNone(bad_items[0]["deadline"])


class FakePortal:
    _started_at = 1.0

    async def _run(self, op):
        return await op()


class CrawlTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(lms, "STATE_PATH", Path(tmp.name) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        # 巡回そのものを確かめるので、続けて呼んだときの短い間の控えは使わない(控えは AssignmentsCacheTest で確かめる)
        env = patch.dict("os.environ", {"KULMS_ASSIGNMENTS_CACHE_SECONDS": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.lms = Lms(FakePortal())
        self.lms._fetch_courses = AsyncMock(return_value=[course("A", "4Q"), course("C", "3Q")])
        self.pages = {
            "A": '<table class="lms-corscoll-table"></table>',
            "C": '<table class="lms-corscoll-table"></table>',
        }

        async def request(method, path, form=None, **kwargs):
            return self.pages[form["kougiId"]], path
        self.lms._request = AsyncMock(side_effect=request)
        self.lms._assignment_list = AsyncMock(return_value=[{"material_id": "X"}])

    def run_at(self, when, **kwargs):
        with patch.object(lms, "now_jst", return_value=when), \
                patch.object(handbook, "quarter_dates", AsyncMock(return_value=DATES_2026)):
            return asyncio.run(self.lms.assignments(**kwargs))

    def opened(self):
        return [c.kwargs["form"]["kougiId"] for c in self.lms._request.await_args_list]

    def test_first_run_opens_all_then_only_current_quarter(self):
        self.run_at(datetime(2026, 12, 7, 9))
        self.assertEqual(self.opened(), ["A", "C"])
        self.assertTrue(self.lms.assignments_info["full_scan"])
        self.lms._request.reset_mock()
        self.run_at(datetime(2026, 12, 8, 9))
        self.assertEqual(self.opened(), ["A"])
        self.assertEqual(self.lms.assignments_info["courses_skipped"], 1)
        self.lms._request.reset_mock()
        self.run_at(datetime(2026, 12, 14, 9))  # 7日たったので、もう一度すべて開く
        self.assertEqual(self.opened(), ["A", "C"])

    def test_unparsable_course_page_falls_back_to_assignment_list(self):
        self.pages["C"] = "<html>メンテナンス中</html>"
        items = self.run_at(datetime(2026, 12, 7, 9))
        self.assertEqual(items, [{"material_id": "X"}])
        self.assertEqual(self.lms.assignments_info["source"], "assignment_list")
        self.assertIn("PortalError", self.lms.assignments_info["fallback_reason"])

    def test_login_required_is_not_hidden(self):
        self.lms._fetch_courses = AsyncMock(side_effect=LoginRequired("ログインしてください"))
        with self.assertRaises(LoginRequired):
            self.run_at(datetime(2026, 12, 7, 9))
        self.lms._assignment_list.assert_not_awaited()

    def test_full_check_reads_assignment_list(self):
        self.run_at(datetime(2026, 12, 7, 9), full_check=True)
        self.lms._request.assert_not_awaited()
        self.assertEqual(self.lms.assignments_info, {"source": "assignment_list", "fallback_reason": None})

    def test_open_courses_tracks_unfinished_and_remembers_course_id(self):
        # 3Q 講義 C に期限先の未提出課題 → 翌日の部分巡回でも C を開く
        self.pages["C"] = page_with("REP0000000000001", "2026/12/10 23:59")
        items = self.run_at(datetime(2026, 12, 7, 9))
        self.assertEqual([i["material_id"] for i in items], ["REP0000000000001"])
        self.assertEqual(self.lms._course_of["REP0000000000001"], "C")

        self.lms._request.reset_mock()
        # 期限切れでも公開中・未提出なら、次回以降も取得する。
        self.pages["C"] = page_with("REP0000000000001", "2026/11/01 23:59")
        self.run_at(datetime(2026, 12, 8, 9))
        self.assertEqual(self.opened(), ["A", "C"])

        self.lms._request.reset_mock()
        items = self.run_at(datetime(2026, 12, 9, 9))
        self.assertEqual(self.opened(), ["A", "C"])
        self.assertEqual([i["material_id"] for i in items], ["REP0000000000001"])

    def test_completed_or_closed_course_leaves_rotation(self):
        for until, status in [("2026/11/01 23:59", "提出済"), ("公開終了", "未提出")]:
            with self.subTest(until=until, status=status):
                lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": ["C"]})
                self.pages["C"] = page_with("REP0000000000001", until, status)
                self.lms._request.reset_mock()
                self.assertEqual(self.run_at(datetime(2026, 12, 8, 9)), [])
                self.assertEqual(self.opened(), ["A", "C"])
                self.lms._request.reset_mock()
                self.run_at(datetime(2026, 12, 9, 9))
                self.assertEqual(self.opened(), ["A"])

    def assignment_list_items(self, name="講義C"):
        return [{"material_id": "REP0000000000001", "kind": "レポート", "course": name,
                 "status": "未提出", "deadline": "2026-12-10T23:59"}]

    def test_full_check_retains_previous_quarter_after_restart(self):
        lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": ["A"]})
        self.lms._assignment_list.return_value = self.assignment_list_items()
        self.run_at(datetime(2026, 12, 8, 9), full_check=True)
        state = lms._load_state()
        self.assertEqual(state["open_courses"], ["A", "C"])
        self.assertEqual(state["full_scan_at"], "2026-12-07T09:00")
        self.pages["C"] = page_with("REP0000000000001", "2026/12/10 23:59")
        # インスタンスを作り直しても、保存済みの講義 ID から課題を再取得できる。
        previous = self.lms
        self.lms = Lms(FakePortal())
        self.lms._fetch_courses = previous._fetch_courses
        self.lms._request = previous._request
        items = self.run_at(datetime(2026, 12, 9, 9))
        self.assertEqual(self.opened(), ["A", "C"])
        self.assertEqual([i["material_id"] for i in items], ["REP0000000000001"])
        self.assertFalse(self.lms.assignments_info["full_scan"])

    def test_fallback_also_retains_discovered_course(self):
        lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": []})
        self.lms._fetch_courses.side_effect = [PortalError("講義一覧の一時エラー"),
                                              [course("A", "4Q"), course("C", "3Q")]]
        self.lms._assignment_list.return_value = self.assignment_list_items()
        self.run_at(datetime(2026, 12, 8, 9))
        self.assertEqual(lms._load_state()["open_courses"], ["C"])
        self.lms._fetch_courses.side_effect = None
        self.pages["C"] = page_with("REP0000000000001", "2026/12/10 23:59")
        items = self.run_at(datetime(2026, 12, 9, 9))
        self.assertEqual(self.opened(), ["A", "C"])
        self.assertEqual([i["material_id"] for i in items], ["REP0000000000001"])

    def test_full_check_keeps_all_exact_name_matches(self):
        lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": []})
        other = {**course("D", "3Q"), "name": "講義C"}
        self.lms._fetch_courses.return_value.append(other)
        self.lms._assignment_list.return_value = self.assignment_list_items()
        self.run_at(datetime(2026, 12, 8, 9), full_check=True)
        self.assertEqual(lms._load_state()["open_courses"], ["C", "D"])

    def test_unresolved_course_forces_next_full_scan(self):
        lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": ["C"]})
        self.lms._assignment_list.return_value = self.assignment_list_items("不明な講義")
        self.run_at(datetime(2026, 12, 8, 9), full_check=True)
        self.assertIsNone(lms._load_state()["full_scan_at"])
        self.assertEqual(lms._load_state()["open_courses"], ["C"])
        self.run_at(datetime(2026, 12, 9, 9))
        self.assertEqual(self.opened(), ["A", "C"])
        self.assertTrue(self.lms.assignments_info["full_scan"])

    def test_course_resolution_failure_preserves_items_and_requests_full_scan(self):
        lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": ["C"]})
        expected = self.assignment_list_items()
        self.lms._assignment_list.return_value = expected
        self.lms._fetch_courses.side_effect = PortalError("一時エラー")
        self.assertEqual(self.run_at(datetime(2026, 12, 8, 9), full_check=True), expected)
        self.assertIsNone(lms._load_state()["full_scan_at"])
        self.assertEqual(lms._load_state()["open_courses"], ["C"])

    def test_failed_full_check_leaves_state_unchanged(self):
        lms._save_state({"year": 2026, "full_scan_at": "2026-12-07T09:00", "open_courses": ["C"]})
        saved = lms.STATE_PATH.read_bytes()
        self.lms._assignment_list.side_effect = PortalError("取得失敗")
        with self.assertRaises(PortalError):
            self.run_at(datetime(2026, 12, 8, 9), full_check=True)
        self.assertEqual(lms.STATE_PATH.read_bytes(), saved)

    def test_full_check_does_not_reuse_previous_academic_year_state(self):
        lms._save_state({"year": 2025, "full_scan_at": "2026-03-01T09:00", "open_courses": ["OLD"]})
        self.lms._assignment_list.return_value = self.assignment_list_items()
        self.run_at(datetime(2026, 12, 8, 9), full_check=True)
        self.assertEqual(lms._load_state(), {"year": 2026, "full_scan_at": None, "open_courses": ["C"]})

    def test_corrupt_state_and_save_error_do_not_fallback(self):
        lms.STATE_PATH.write_text('{"year": 2026, "full_scan_at": "broken", "open_courses": null}', encoding="utf-8")
        with patch.object(Path, "replace", side_effect=OSError("locked")):
            self.run_at(datetime(2026, 12, 7, 9))
        self.assertEqual(self.lms.assignments_info["source"], "courses")
        self.assertTrue(self.lms.assignments_info["full_scan"])
        self.lms._assignment_list.assert_not_awaited()

    def test_year_rollover_and_missing_calendar_trigger_full_scan(self):
        self.run_at(datetime(2026, 12, 7, 9))
        self.lms._request.reset_mock()
        # 年度が変わると state をリセットして全講義巡回
        with patch.object(lms, "now_jst", return_value=datetime(2027, 4, 10, 9)), \
                patch.object(handbook, "quarter_dates", AsyncMock(return_value=None)):
            asyncio.run(self.lms.assignments())
        self.assertEqual(self.opened(), ["A", "C"])
        self.assertTrue(self.lms.assignments_info["full_scan"])
        self.assertIsNone(self.lms.assignments_info["active_quarters"])


if __name__ == "__main__":
    unittest.main()
