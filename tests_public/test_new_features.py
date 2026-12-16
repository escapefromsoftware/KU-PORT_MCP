"""Offline tests for get_changes, material search, bulk save and calendar export (synthetic data, no browser).

Run: python -m unittest discover -s tests_public -v
"""

import asyncio
import copy
import io
import os
import tempfile
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import server
from kuport import changes as chg
from kuport import materials as mat
from kuport import schedule as sched
from kuport.gdrive import Drive
from kuport.lms import Lms
from kuport.portal import LoginRequired, PortalError

NOW = datetime(2030, 12, 1, 9, 0)


def material(mid="SRY0000000001", kind="資料", title="資料1", until=None, status="未参照", openable=True):
    return {"material_id": mid, "kind": kind, "title": title, "until": until, "status": status, "openable": openable}


def lesson(title="第1回", day=None, materials=(), description="", urls=()):
    return {"title": title, "date": day, "until": None, "attendance": None, "description": description,
            "urls": list(urls), "materials": list(materials)}


INFO = {"course_id": "KOG1", "name": "架空の授業", "day": "月", "period": "1限", "term": "4Q"}


def lms_state(*lessons, info=INFO):
    return chg.lms_state([(info, {"lessons": list(lessons)})])


class ChangesTest(unittest.TestCase):
    def changes(self, old, new):
        return [(c["change"], c.get("title")) for c in chg.diff_lms(old, new)]

    def test_lms_additions_deadlines_and_grading(self):
        old = lms_state(lesson(materials=[material("REP1", "レポート", "課題", "2030/12/10 24:00", "提出済")]))
        new = lms_state(lesson(description="追記", materials=[
            material("REP1", "レポート", "課題", "2030/12/12 24:00", "評価済"), material("SRY2", title="追加資料")]))
        self.assertEqual(self.changes(old, new), [
            ("説明文の変更", "第1回"), ("期限の変更", "課題"), ("状態の変更", "課題"), ("追加", "追加資料")])

    def test_own_actions_and_natural_closing_are_not_changes(self):
        old = lms_state(lesson(materials=[material(status="未参照"), material("REP1", "レポート", "課題", "2030/12/10 24:00", "未提出")]))
        new = lms_state(lesson(materials=[material(status="参照済"), material("REP1", "レポート", "課題", "公開終了", "提出済")]))
        self.assertEqual(self.changes(old, new), [])

    def test_returned_report_is_a_change(self):
        old = lms_state(lesson(materials=[material("REP1", "レポート", "課題", None, "提出済")]))
        new = lms_state(lesson(materials=[material("REP1", "レポート", "課題", None, "未提出")]))
        self.assertEqual(self.changes(old, new), [("状態の変更", "課題")])

    def test_courses_not_opened_this_time_are_kept(self):
        other = {**INFO, "course_id": "KOG2", "name": "別の授業"}
        state = {"areas": {}, "history": []}
        self.assertIsNone(chg.compare(state, "lms", lms_state(lesson()), NOW))
        self.assertEqual([c["change"] for c in chg.compare(state, "lms", lms_state(lesson(), info=other), NOW)], ["新しい講義"])
        self.assertEqual(set(state["areas"]["lms"]["data"]), {"KOG1", "KOG2"})
        self.assertEqual(chg.compare(state, "lms", lms_state(lesson()), NOW), [])

    def test_replaced_material_and_link_are_changes(self):
        old = lms_state(lesson(urls=["https://example.com/a"], materials=[material(status="参照済")]))
        new = lms_state(lesson(urls=["https://example.com/b"], materials=[material(status="一部参照")]))
        self.assertEqual(self.changes(old, new), [("説明文の変更", "第1回"), ("資料の更新", "資料1")])

    def test_emptied_course_is_not_compared(self):
        state = {"areas": {}, "history": []}
        chg.compare(state, "lms", lms_state(lesson(materials=[material()])), NOW)
        self.assertEqual(chg.compare(state, "lms", lms_state(), NOW), [])
        self.assertEqual(chg.compare(state, "lms", lms_state(lesson(materials=[material()])), NOW), [])

    def test_new_academic_year_starts_over(self):
        state = {"areas": {}, "history": []}
        chg.compare(state, "lms", lms_state(lesson()), NOW)
        other = {**INFO, "course_id": "KOG2"}
        self.assertIsNone(chg.compare(state, "lms", lms_state(lesson(), info=other), datetime(2031, 4, 1)))
        self.assertEqual(set(state["areas"]["lms"]["data"]), {"KOG2"})

    def test_notices_ignore_order_and_reappearance(self):
        def notices(*titles):
            items = [{"title": t, "sender": "教務課", "date": "2030/12/01", "unread": True, "nth": titles[:i].count(t)}
                     for i, t in enumerate(titles)]
            return chg.notices_state({"tab": "時間割変更", "sections": [{"items": items}]})
        state = {"areas": {}, "history": []}
        chg.compare(state, "class_changes", notices("休講"), NOW)
        self.assertEqual([c["title"] for c in chg.compare(state, "class_changes", notices("補講", "休講"), NOW)], ["補講"])
        self.assertEqual(len(chg.compare(state, "class_changes", notices("休講", "休講"), NOW)), 1)  # 同じ件名の2件目
        self.assertEqual(chg.compare(state, "class_changes", notices(), NOW), [])
        self.assertEqual(chg.compare(state, "class_changes", notices("休講", "補講"), NOW), [])
        with self.assertRaises(PortalError):
            chg.notices_state({"tab": None, "empty": False, "sections": []})

    def test_partly_read_screen_is_rejected(self):
        def grades(n):
            return chg.grades_state({"courses": [{"name": f"架空{i}", "grade": "A"} for i in range(n)]})
        state = {"areas": {}, "history": []}
        with self.assertRaises(PortalError):  # 初回でも、空なら記録しない
            chg.compare(state, "grades", grades(0), NOW)
        chg.compare(state, "grades", grades(10), NOW)
        with self.assertRaises(PortalError):
            chg.compare(state, "grades", grades(4), NOW)
        self.assertEqual(len(chg.compare(state, "grades", grades(9), NOW)), 1)

    def test_concurrent_checks_keep_both_records(self):
        """取得している間に別のクライアントが保存した記録を、上書きしない。"""
        async def slow_bulletins(*_args, **_kwargs):
            other = chg.load()
            chg.compare(other, "grades", chg.grades_state({"courses": [{"name": "架空", "grade": "A"}]}), NOW)
            chg.save(other)
            return ""
        with tempfile.TemporaryDirectory() as tmp, patch.object(chg, "STATE_PATH", Path(tmp) / "s.json"), \
                patch.object(server.portal, "bulletins", slow_bulletins), \
                patch.object(server.parsers, "parse_bulletin_list", return_value={"tab": "時間割変更", "sections": []}):
            asyncio.run(server.get_changes(["class_changes"]))
            self.assertEqual(set(chg.load()["areas"]), {"grades", "class_changes"})
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["s.json"])  # ロックと一時ファイルが残らない

    def test_lock_waits_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(chg, "STATE_PATH", Path(tmp) / "s.json"):
            lock = Path(tmp) / "s.json.lock"
            lock.touch()
            with patch.object(chg.time, "monotonic", side_effect=[0, 99]), self.assertRaises(PortalError):
                with chg.locked():
                    pass
            os.utime(lock, (1, 1))  # 途中で落ちたクライアントが残したもの
            with chg.locked():
                self.assertTrue(lock.exists())
            self.assertFalse(lock.exists())

    def test_grades(self):
        def state(grade, gpa):
            return chg.grades_state({"courses": [{"year": 2030, "term": "4Q", "name": "架空", "teacher": "T", "credits": 2.0,
                                                  "grade": grade, "in_progress": grade is None}], "gpa_total": gpa, "gpa_by_term": []})
        self.assertEqual([c["change"] for c in chg.diff_grades(state(None, 3.0), state("A", 3.1))], ["成績の発表", "通算GPA"])

    def test_unreadable_screen_keeps_previous_record(self):
        state = {"areas": {}, "history": []}
        good = chg.grades_state({"courses": [{"name": "架空", "grade": "A"}]})
        chg.compare(state, "grades", good, NOW)
        before = copy.deepcopy(state)
        with self.assertRaises(PortalError):
            chg.compare(state, "grades", chg.grades_state({}), NOW)
        self.assertEqual(state, before)

    def test_tool_records_and_replays_history(self):
        notices = [{"tab": "時間割変更", "sections": s} for s in (
            [], [{"items": [{"title": "休講: 架空", "unread": True}]}], [{"items": [{"title": "休講: 架空", "unread": False}]}])]
        with tempfile.TemporaryDirectory() as tmp, patch.object(chg, "STATE_PATH", Path(tmp) / "s.json"), \
                patch.object(server.portal, "bulletins", AsyncMock(return_value="")), \
                patch.object(server.parsers, "parse_bulletin_list", side_effect=notices):
            def call(**kwargs):
                return asyncio.run(server.get_changes(["class_changes"], **kwargs))
            self.assertEqual(call()["first_time"], ["class_changes"])
            self.assertEqual(call()["changes"]["class_changes"][0]["title"], "休講: 架空")
            self.assertEqual(call()["count"], 0)  # 既読になっただけでは変更にしない
            self.assertEqual(call(history_days=3)["count"], 1)


def office(parts):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return data.getvalue()


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
P = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
LONG = "架空の授業の説明をここに書いておきます。" * 3
RELS = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'


class MaterialsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "lms"
        folder = self.root / "架空の授業" / "01 第1回"
        folder.mkdir(parents=True)
        index = patch.object(mat, "INDEX_DIR", Path(tmp.name) / "index")
        index.start()
        self.addCleanup(index.stop)
        (folder / "a.docx").write_bytes(office({"word/document.xml":
            f"<w:document {W}><w:body><w:p><w:r><w:t>期末試験の</w:t></w:r><w:r><w:t>範囲は第3章</w:t></w:r></w:p></w:body></w:document>"}))
        (folder / "b.pptx").write_bytes(office({
            # 並び順はファイル名ではなく presentation.xml で決まる
            "ppt/presentation.xml": f'<p {P}><sldId id="1" r:id="r2"/><sldId id="2" r:id="r1"/></p>',
            "ppt/_rels/presentation.xml.rels": f'<Relationships {RELS}><Relationship Id="r1" Type="x/slide" Target="slides/slide1.xml"/>'
                                               '<Relationship Id="r2" Type="x/slide" Target="slides/slide2.xml"/></Relationships>',
            "ppt/slides/slide1.xml": f"<s {P}><a:p><a:r><a:t>二枚目のスライド。{LONG}</a:t></a:r></a:p></s>",
            "ppt/slides/slide2.xml": f"<s {P}><a:p><a:r><a:t>一枚目のスライド。{LONG}</a:t></a:r></a:p></s>"}))
        (folder / "c.txt").write_bytes("線形リストの実装".encode("cp932"))
        (folder / "broken.docx").write_bytes(b"not a zip")

    def search(self, query, course=None):
        return mat.search(self.root, query, course, 10, 30)

    def test_finds_text_in_each_format(self):
        self.assertEqual(self.search("期末 範囲")["hits"][0]["file"], "架空の授業/01 第1回/a.docx")
        self.assertEqual([(h["file"][-6:], h["page"]) for h in self.search("二枚目")["hits"]], [("b.pptx", 2)])
        self.assertEqual(self.search("線形リスト", "架空")["count"], 1)
        self.assertEqual(self.search("線形リスト", "別の授業")["files"], 0)

    def test_reports_unreadable_files(self):
        self.assertEqual([u["file"][-11:] for u in self.search("なし")["unreadable"]], ["broken.docx"])

    def test_index_follows_file_changes(self):
        path = self.root / "架空の授業" / "01 第1回" / "c.txt"
        self.search("線形")
        path.write_text("二分探索木の説明", encoding="utf-8")
        self.assertEqual(self.search("線形リスト")["count"], 0)
        self.assertEqual(self.search("二分探索木")["count"], 1)

    def test_counts_all_pages_but_lists_three_per_file(self):
        (self.root / "架空の授業" / "long.txt").write_text("\n".join(["線形" + "あ" * 1400] * 5), encoding="utf-8")
        result = self.search("線形")
        self.assertEqual(result["count"], 6)
        self.assertEqual(sum(h["file"].endswith("long.txt") for h in result["hits"]), 3)
        self.assertEqual(self.search("broken")["file_names"], ["架空の授業/01 第1回/broken.docx"])

    def test_utf16_text_and_missing_slide(self):
        path = self.root / "u.txt"
        path.write_text("二分探索木の説明", encoding="utf-16")
        self.assertEqual(mat.extract(path), ["二分探索木の説明\n"])
        (self.root / "gap.pptx").write_bytes(office({
            "ppt/presentation.xml": f'<p {P}><sldId id="1" r:id="none"/><sldId id="2" r:id="r1"/></p>',
            "ppt/_rels/presentation.xml.rels": f'<Relationships {RELS}><Relationship Id="r1" Type="x/slide" Target="slides/s.xml"/></Relationships>',
            "ppt/slides/s.xml": f"<s {P}><a:p><a:r><a:t>二枚目</a:t></a:r></a:p></s>"}))
        self.assertEqual(mat.extract(self.root / "gap.pptx"), ["", "二枚目"])

    def test_repeated_parts_hit_the_total_limit(self):
        slides = "".join(f'<sldId id="{i}" r:id="r1"/>' for i in range(50))
        path = self.root / "bomb.pptx"
        path.write_bytes(office({
            "ppt/presentation.xml": f"<p {P}>{slides}</p>",
            "ppt/_rels/presentation.xml.rels": f'<Relationships {RELS}><Relationship Id="r1" Type="x/slide" Target="slides/s.xml"/></Relationships>',
            "ppt/slides/s.xml": f"<s {P}><a:p><a:r><a:t>{'あ' * 1000}</a:t></a:r></a:p></s>"}))
        self.assertEqual(len(mat.extract(path)), 50)
        with patch.object(mat, "MAX_XML_BYTES", 50_000), self.assertRaises(ValueError):
            mat.extract(path)

    def test_links_to_outside_are_not_searched(self):
        (self.root.parent / "secret.txt").write_text("秘密の言葉", encoding="utf-8")
        try:
            (self.root / "架空の授業" / "link.txt").symlink_to(self.root.parent / "secret.txt")
        except OSError:
            self.skipTest("シンボリックリンクを作る権限がない")
        self.assertEqual(self.search("秘密の言葉")["count"], 0)

    def test_time_budget(self):
        self.assertEqual(mat.search(self.root, "期末", None, 10, -1)["not_yet_indexed"], 4)

    def test_problem(self):
        self.assertIsNone(mat.problem(["期末試験 α≦β ①【重要】 exam 2030"]))
        self.assertIn("文字化け", mat.problem(["సࡌɾસૹېݫ"]))
        self.assertIn("ほとんどない", mat.problem(["1", "2", "3"]))

    def test_rejects_entities_and_outside_paths(self):
        (self.root / "x.docx").write_bytes(office({"word/document.xml": '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'}))
        self.assertEqual(mat.pages_of(self.root / "x.docx"), [])
        (self.root / "y.docx").write_bytes(office({"word/document.xml": '<?xml version="1.0" encoding="utf-16"?>'
                                                   '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'.encode("utf-16")}))
        with self.assertRaisesRegex(ValueError, "想定外"):
            mat.extract(self.root / "y.docx")
        (self.root.parent / "secret.txt").write_text("secret", encoding="utf-8")
        for file in ("../secret.txt", str(self.root.parent / "secret.txt")):
            with self.subTest(file=file), self.assertRaises(PortalError):
                mat.read(self.root, file, 1, 1)


class SaveDayTest(unittest.TestCase):
    def run_day(self, material_results, lessons, days=("月",)):
        lms = Lms.__new__(Lms)
        info = {**INFO, "day": days[0], "days": set(days)}
        with patch.object(lms, "course_pages", AsyncMock(return_value=[(info, {"lessons": lessons})])), \
                patch.object(lms, "material", AsyncMock(side_effect=material_results)) as opened:
            return asyncio.run(lms.save_day(date(2030, 12, 2), "月", Path("x"), 60)), opened

    def test_saves_only_that_day_and_never_opens_tests(self):
        result, opened = self.run_day([{"items": [{"name": "a", "saved": ["x/a.pdf"]}]}], [
            lesson("第1回", "2030/11/25", [material("SRY1")]),
            lesson("第2回", "2030/12/02", [material("SRY2"), material("TES1", "テスト", "小テスト"),
                                          material("SRY3", openable=False)])])
        self.assertEqual([c.args[0] for c in opened.await_args_list], ["SRY2"])
        self.assertEqual((result["lessons"][0]["saved"], len(result["lessons"][0]["tasks"])), (["x/a.pdf"], 1))

    def test_stops_opening_after_login_is_required(self):
        for first in ({"items": [{"name": "a", "download_error": "要ログイン", "login_required": True}]}, LoginRequired("要ログイン")):
            with self.subTest(first=type(first).__name__):
                result, opened = self.run_day([first], [lesson("第2回", "2030/12/02", [material("SRY1"), material("SRY2")])])
                self.assertEqual(opened.await_count, 1)
                self.assertEqual(result["login_required"], "要ログイン")
                self.assertEqual([r["material_id"] for r in result["remaining"]], ["SRY1", "SRY2"])

    def test_undated_course_is_reported_without_opening(self):
        for days in (("月",), ("水", "月")):  # 週2回の講義は、どちらの曜日でも知らせる
            with self.subTest(days=days):
                result, opened = self.run_day([], [lesson("第2回", None, [material("SRY1")])], days)
                opened.assert_not_awaited()
                self.assertEqual(result["no_dated_lesson"][0]["unviewed"][0]["material_id"], "SRY1")

    def test_stops_when_files_cannot_be_written(self):
        def wrapped(cause):  # Portal._run が包んだ形
            error = PortalError("ポータル操作中にエラーが発生しました")
            error.__cause__ = cause
            return error
        lessons = [lesson("第2回", "2030/12/02", [material("SRY1"), material("SRY2")])]
        result, opened = self.run_day([wrapped(OSError(28, "No space left"))], lessons)
        self.assertEqual((opened.await_count, "save_error" in result, len(result["remaining"])), (1, True, 2))
        result, opened = self.run_day([wrapped(TimeoutError()), {"items": []}], lessons)  # 通信の失敗なら続ける
        self.assertEqual((opened.await_count, "save_error" in result, len(result["lessons"][0]["errors"])), (2, False, 1))

    def test_links_in_material_are_listed(self):
        items = [{"name": "a", "saved": ["x/a.pdf"], "description_urls": ["https://example.com/"]}]
        result, _ = self.run_day([{"items": items}], [lesson("第2回", "2030/12/02", [material()], urls=["https://example.com/"])])
        self.assertEqual(result["lessons"][0]["links"], ["https://example.com/"])


class DriveLoginTest(unittest.TestCase):
    def test_login_error_while_exporting_document_is_not_hidden(self):
        drive = Drive.__new__(Drive)
        with patch.object(drive, "_get", AsyncMock(return_value=(b"<html>", {"content-type": "text/html"}, "https://docs.google.com/document/d/abcdefghij0123456789xyz/edit"))), \
                patch.object(drive, "_doc", AsyncMock(side_effect=LoginRequired("要ログイン"))), self.assertRaises(LoginRequired):
            asyncio.run(drive._file("abcdefghij0123456789xyz", Path("x"), "資料"))


QUARTERS = {1: {"start": "2030-04-08", "end": "2030-06-06"}, 2: {"start": "2030-06-10", "end": "2030-09-02"},
            3: {"start": "2030-09-09", "end": "2030-11-03"}, 4: {"start": "2030-11-07", "end": "2031-03-01"}}


def course(day="月", period=2, **kwargs):
    return {"day": day, "period": period, "name": "架空の授業 [情報][対面]", "teachers": ["架空 教員"], "room": "101",
            "campus": "八王子", "code": "A0000001", "note": "複数回", **kwargs}


class ScheduleTest(unittest.TestCase):
    DAYS = {date(2030, 12, 2): {"kinds": ["4Q", "後期"]}, date(2030, 12, 4): {"kinds": ["4Q", "後期"], "as_weekday": "月"},
            date(2030, 12, 9): {"kinds": ["後期"]}}

    def events(self, *classes):
        return sched.class_events(list(classes), 4, QUARTERS, self.DAYS, date(2030, 12, 1), date.max)

    def test_substitute_days_and_kinds(self):
        self.assertEqual([e["start"].day for e in self.events(course())], [2, 4])  # 4(水) は月曜の授業を行う日
        self.assertEqual([e["start"].day for e in self.events(course(note="複数学期"))], [2, 4, 9])
        self.assertEqual(self.events(course("水")), [])

    def test_consecutive_third_period(self):
        pair = [course(period=p, name="架空の授業 [連続][対面]") for p in (2, 3)]
        self.assertEqual(self.events(*pair)[1]["start"].strftime("%H:%M"), "11:50")
        self.assertEqual(self.events(pair[1])[0]["start"].strftime("%H:%M"), "12:30")

    def test_check_rejects_missing_days(self):
        days = {}
        for q in sched.QUARTERS:
            start = date.fromisoformat(QUARTERS[q]["start"])
            kinds = sorted({sched.SEMESTER[q], *([f"{q}Q"] if q in (2, 4) else [])})
            days.update({start + timedelta(n): {"kinds": kinds} for n in range(49) if (start + timedelta(n)).weekday() < 6})
        self.assertTrue(sched.check_class_days(days, QUARTERS))
        one = date(2030, 4, 17)
        self.assertFalse(sched.check_class_days({d: v for d, v in days.items() if d != one}, QUARTERS))  # 1日だけ欠ける
        no_semester = {d: {"kinds": [k for k in v["kinds"] if k != "後期" or d < date(2030, 11, 7)]} for d, v in days.items()}
        self.assertFalse(sched.check_class_days(no_semester, QUARTERS))  # 4Q で後期の色だけ読めない
        self.assertEqual(sched.current_quarter(date(2030, 6, 8), days, QUARTERS), 2)  # 1Q と 2Q の間の休み
        self.assertEqual(sched.current_quarter(date(2031, 3, 20), days, QUARTERS), 4)
        self.assertFalse(sched.check_class_days(None, QUARTERS))

    def test_uids_and_location_without_ids(self):
        events = self.events(course(code=None, name="授業A"), course(code=None, name="授業B"))
        self.assertEqual(len({e["uid"] for e in events}), len(events))
        due = {"deadline": "2030-12-03T00:00", "kind": "レポート", "title": "第1回", "status": "未提出"}
        a, b = sched.deadline_events([{**due, "course": "授業A"}, {**due, "course": "授業B"}])
        self.assertNotEqual(a["uid"], b["uid"])
        self.assertEqual([self.events(course(room=None, campus=c))[0]["location"] for c in ("八王子 遠隔", "八王子")], ["遠隔", "八王子"])

    def test_ics(self):
        import icalendar

        events = self.events(course(name="長い名前の授業、" * 12)) + sched.deadline_events([
            {"deadline": "2030-12-03T00:00", "deadline_text": "2030/12/02 24:00", "kind": "レポート", "title": "a;b,c\\d",
             "status": "未提出", "course": "架空", "material_id": "REP1"}])
        raw = sched.build_ics(events, "名前", datetime(2030, 12, 1, tzinfo=timezone.utc)).encode("utf-8")
        self.assertLessEqual(max(map(len, raw.split(b"\r\n"))), 75)
        parsed = icalendar.Calendar.from_ical(raw).walk("VEVENT")
        self.assertEqual(parsed[0]["DTSTART"].dt, datetime(2030, 12, 2, 1, 10, tzinfo=timezone.utc))
        self.assertEqual(str(parsed[-1]["SUMMARY"]), "【締切】架空: a;b,c\\d")
        self.assertEqual(str(parsed[0]["SUMMARY"]), "長い名前の授業、" * 12)


if __name__ == "__main__":
    unittest.main()
