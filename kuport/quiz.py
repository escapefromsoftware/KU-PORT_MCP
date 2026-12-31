"""Ku-LMS のテスト(小テスト・課題)の開始・解答の保存・提出。画面の移動とログインは Lms(kuport/lms.py)のものを使う。

画面は3つある(2026-12 に、1問ずつ表示される選択式のテストで確かめた):
- 開始前(star_form): 問題数・満点・制限時間・状況・再受験の可否。開くだけでは「未実施」のまま。「テスト開始」で「実施中」になる
- 問題(quee_form): 1問ずつ表示される。「次へ」「見直し」で移ると、選んだ答えが保存される
- 見直し(chkl_form): 問題ごとに解答したかの一覧。「提出」はここと問題の画面にある
「実施中」のテストは、画面を閉じても残り、「テスト開始」で続きから入れる(保存した答えも残る)。

- 選択肢や問題の並びが開くたびに変わるテストがあり得るので、問題は question_id、答えは選択肢の文字で指定させる。
- 見たことのない形の問題(記述・複数選択・画像の選択肢など)には答えを入れない。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime

from playwright.async_api import Page

from .lms import VERIFY_WAIT_S, Lms, _breadcrumb, _clean, _is_done, _multiline, _nz, _soup, _text, parse_lms_datetime
from .portal import NAV_TIMEOUT_MS, NotSent, PortalError
from .yoyaku import now_jst

QUIZ_KIND = "03"
START_FORM, QUESTION_FORM, REVIEW_FORM = "star_form", "quee_form", "chkl_form"
NOT_STARTED, IN_PROGRESS = "未実施", "実施中"
CHOICE, UNSUPPORTED = "選択", "未対応"
PRESENT_MESSAGE = "提出してよろしいですか"  # 提出の確認ダイアログの文言
MAX_QUESTIONS = 100
SCREEN_CHANGED = "(画面が変わったか、このツールで扱えない形のテストの可能性があります)"
# 画面で選んだ状態は HTML の属性には出ないので、読む前に写しておく
STAMP_JS = "() => document.querySelectorAll('input[type=radio], input[type=checkbox]').forEach(i => i.toggleAttribute('checked', i.checked))"


# ------------------------------------------------------------------ 解析


def screen_of(html: str) -> str | None:
    """テストのどの画面か(フォームの ID)。どれでもなければ None。"""
    soup = _soup(html)
    return next((f for f in (START_FORM, QUESTION_FORM, REVIEW_FORM) if soup.find("form", id=f)), None)


def parse_start(html: str) -> dict:
    """開始前の画面。"""
    soup = _soup(html)
    form = soup.find("form", id=START_FORM)
    if form is None:
        raise PortalError(f"Ku-LMS のテストの開始前の画面が読めませんでした{SCREEN_CHANGED}。")
    crumbs = _breadcrumb(soup)
    rows = [(_text(th), _text(th.find_next_sibling("td"))) for th in form.find_all("th")]
    # 空欄や項目の欠落を、制限なしを表す「-」と区別する。
    limits = [value for name, value in rows if name == "制限時間"]
    if len(limits) != 1 or not limits[0]:
        raise PortalError("制限時間を確認できません。Ku-LMS の画面でテストを確認してください。")
    fields = {name: _nz(value) for name, value in rows}
    if not fields.get("状況") or not fields.get("再受験"):
        raise PortalError(f"Ku-LMS のテストの状況・再受験の可否が読めませんでした{SCREEN_CHANGED}。")
    dates = re.findall(r"\d{4}/\d{1,2}/\d{1,2}\D+?\d{1,2}:\d{2}", fields.get("公開期間") or "")
    deadline = parse_lms_datetime(dates[-1]) if dates else None
    count = fields.get("問題数") or ""
    return {
        "title": crumbs[-1] if crumbs else None,
        "course": crumbs[0] if crumbs else None,
        "lesson": crumbs[1] if len(crumbs) > 2 else None,
        "status": fields["状況"],
        "question_count": int(count) if count.isdigit() else None,
        "points": fields.get("満点"),
        "time_limit": fields["制限時間"],  # None は明示された「-」のみ
        "retake": fields["再受験"],
        "period": fields.get("公開期間"),
        "deadline": deadline.isoformat(timespec="minutes") if deadline else None,
        "results_open": fields.get("結果公開日時"),
        "can_start": bool(form.find(onclick=re.compile(r"formStart\("))),
    }


def parse_question(html: str) -> dict:
    """問題の画面。type が「選択」のもの(1つだけ選ぶ、文字の選択肢)だけ、答えを入れられる。
    _inputs は選択肢の文字 → 入力欄の ID。"""
    soup = _soup(html)
    form = soup.find("form", id=QUESTION_FORM)
    boxes = form.select(".testProbVox") if form else []
    flag = form.find("input", attrs={"name": "minaosi"}) if form else None
    position = re.search(r"(\d+)\s*/\s*(\d+)", _text(form.select_one(".centerLabel")) if form else "")
    if len(boxes) != 1 or flag is None or not flag.get("value") or not position:
        raise PortalError(f"Ku-LMS のテストの問題を読めませんでした{SCREEN_CHANGED}。")
    title = form.select_one(".lms-category-title")
    points = re.search(r"配点\s*[:：]\s*(\d+)", _text(title))
    problem, area = boxes[0].find(id="HTMLEditor_mondai"), boxes[0].select_one(".testAnsVox")
    images = len(problem.find_all("img")) if problem else 0
    text = _multiline(problem)
    if not text and not images:
        raise PortalError(f"Ku-LMS のテストの問題文を読めませんでした{SCREEN_CHANGED}。")

    fields = [el for el in (area or boxes[0]).find_all(["input", "textarea", "select"])
              if el.get("type") != "hidden" and el is not flag and el.get("name") != "minaosi"]
    options: dict[str, str] = {}
    current = None
    supported = area is not None and len(fields) >= 2 and len({el.get("name") for el in fields}) == 1 \
        and all(el.name == "input" and el.get("type") == "radio" and el.get("id") for el in fields)
    for el in fields if supported else []:
        item = el.find_parent("li")
        label = re.sub(r"^\(\d+\)\s*[:：]\s*", "", _text(item))
        # 画像だけの選択肢や同じ文字の選択肢は、文字では選び分けられない
        if not label or label in options or item.find("img"):
            supported = False
            break
        options[label] = el["id"]
        if el.has_attr("checked"):
            current = label
    return {
        "no": int(position[1]), "total": int(position[2]), "question_id": flag["value"],
        "points": int(points[1]) if points else None, "question": text, "images": images,
        "type": CHOICE if supported else UNSUPPORTED,
        "options": list(options) if supported else [],
        "answer": current if supported else None,
        "_inputs": options if supported else {},
    }


def parse_review(html: str) -> list[dict]:
    """見直しの画面 → [{no, question_id, answered}]。"""
    form = _soup(html).find("form", id=REVIEW_FORM)
    rows = []
    for tr in form.find_all("tr") if form else []:
        cells = {td.get("data-label"): td for td in tr.find_all("td")}
        link = tr.find(onclick=re.compile(r"formTstJissi\("))
        number = _text(cells.get("No."))
        if link is None or not number.isdigit() or "解答" not in cells:
            continue
        rows.append({"no": int(number), "question_id": re.search(r"formTstJissi\('([^']+)'", link["onclick"])[1],
                     "answered": _text(cells["解答"]) == "済"})
    if not rows:
        raise PortalError(f"Ku-LMS のテストの見直しの画面を読めませんでした{SCREEN_CHANGED}。")
    return rows


def _public(question: dict) -> dict:
    return {k: v for k, v in question.items() if not k.startswith("_") and k != "total" and not (k == "images" and not v)}


def _pinned(info: dict, questions: list[dict]) -> dict:
    """並び替えを許しながら、確認した受験条件・設問・選択肢・解答を照合する。"""
    return {
        "quiz": dict(info),
        "questions": {
            q["question_id"]: (q["type"], q["question"], q["images"], q["points"],
                               tuple(sorted(q["options"])), q["answer"], q["answered"])
            for q in questions
        },
    }


# ------------------------------------------------------------------ 画面操作


class Quiz:
    def __init__(self, lms: Lms) -> None:
        self.lms = lms
        self.portal = lms.portal

    async def _run(self, op, progress: dict | None = None):
        """op を実行する。progress を渡したとき(開始・提出)は、送る前の失敗だけを NotSent にし、自動ではやり直さない。"""
        try:
            return await (self.portal._run_commit(op, progress) if progress is not None else self.portal._run(op))
        finally:
            # テストの状況が変わり得るので、控えの画面と課題一覧を捨てる
            self.lms._assignments_cache = self.lms._at_course = None
            self.lms._pages.clear()

    async def _open(self, material_id: str, course: str | None) -> tuple[Page, dict]:
        """開始前の画面を開く(まだ開始しない)。"""
        page, html, _ = await self.lms._open_material(material_id, course, browser=True, kinds=(QUIZ_KIND,))
        info = parse_start(html)
        if _is_done(info["status"]):
            raise PortalError(f"このテストは「{info['status']}」です(再受験: {info['retake']})。結果は Ku-LMS の画面で確認してください。")
        if info["status"] not in (NOT_STARTED, IN_PROGRESS) or not info["can_start"]:
            raise PortalError(f"このテストは始められない状態です(状況: {info['status']})。")
        return page, info

    async def _in_progress(self, material_id: str, course: str | None) -> tuple[Page, dict]:
        page, info = await self._open(material_id, course)
        if info["status"] != IN_PROGRESS:
            raise PortalError("このテストはまだ始めていません。先に start_lms_quiz で開始してください。")
        return page, info

    async def _go(self, page: Page, script: str) -> str:
        """画面のボタンと同じ処理を呼び、移った先の HTML を返す。"""
        async with page.expect_navigation(wait_until="load", timeout=NAV_TIMEOUT_MS):  # 問題文は読み込み後に入る
            await page.evaluate(script)
        await page.evaluate(STAMP_JS)
        return await self.portal._content(page)

    async def _review(self, page: Page) -> list[dict]:
        return parse_review(await self._go(page, "formReview()"))

    async def _walk(self, page: Page, answers: dict[str, str] | None = None) -> tuple[list[dict], dict[str, str]]:
        """開始前の画面から入り、全問を順に読んで、見直しの画面で終わる → (問題, 入れられなかった答え {question_id: 理由})。
        answers(question_id → 選択肢の文字)があれば、読みながら選ぶ(次の画面に移るときに保存される)。"""
        question = parse_question(await self._go(page, "formStart()"))
        if question["no"] != 1:
            first = (await self._review(page))[0]["question_id"]
            question = parse_question(await self._jump(page, first))
        if question["total"] > MAX_QUESTIONS:
            raise PortalError(f"問題が {question['total']} 問あります。{MAX_QUESTIONS} 問を超えるテストは Ku-LMS の画面で受けてください。")
        questions, problems = [], {}
        while True:
            questions.append(question)
            wanted = (answers or {}).get(question["question_id"])
            if wanted is not None and (problem := await self._choose(page, question, wanted)):
                problems[question["question_id"]] = problem
            if question["no"] >= question["total"]:
                break
            following = parse_question(await self._go(page, "formNext()"))
            if following["no"] != question["no"] + 1:
                raise PortalError(f"テストの次の問題に進めませんでした(No.{question['no']} の次が No.{following['no']})。")
            question = following
        rows = await self._review(page)
        reviewed = {r["question_id"]: r["answered"] for r in rows}
        if (len(rows) != len(reviewed) or len(questions) != len(reviewed)
                or set(reviewed) != {q["question_id"] for q in questions}):
            raise PortalError(f"テストの問題と見直しの画面が合いません{SCREEN_CHANGED}。")
        for q in questions:
            q["answered"] = reviewed[q["question_id"]]
        return questions, problems

    async def _jump(self, page: Page, question_id: str) -> str:
        if not re.fullmatch(r"\w+", question_id):
            raise PortalError("テストの問題の ID を読めませんでした。")
        return await self._go(page, f"formTstJissi('{question_id}')")

    @staticmethod
    async def _choose(page: Page, question: dict, wanted: str) -> str | None:
        """今の問題の選択肢を選ぶ。選べなければ理由を返す(何も変えない)。"""
        if question["type"] != CHOICE:
            return "このツールで答えられない形の問題です。Ku-LMS の画面で答えてください。"
        target = question["_inputs"].get(_clean(wanted))
        if target is None:
            return f"「{wanted}」という選択肢はありません。選択肢: {' / '.join(question['options'])}"
        await page.evaluate("id => document.getElementById(id).click()", target)
        if not await page.locator(f"[id='{target}']").is_checked():
            return "選択肢を選べませんでした。Ku-LMS の画面で答えてください。"
        return None

    async def start(self, material_id: str, course: str | None, commit: bool = False, expected: dict | None = None) -> dict:
        """テストを始めて全問を返す。commit=False で「未実施」なら、開始前の画面を読むだけ(開始しない)。
        「実施中」なら、commit によらず続きから読む(新しく始めるわけではない)。"""
        progress = {"sent": False}

        async def op():
            page, info = await self._open(material_id, course)
            if info["status"] == NOT_STARTED:
                if info["question_count"] and info["question_count"] > MAX_QUESTIONS:
                    raise PortalError(f"{MAX_QUESTIONS} 問を超えるテストは Ku-LMS の画面で受けてください。")
                if not commit:
                    return {"status": "preview", "material_id": material_id, "quiz": info, "_pinned": info,
                            "warnings": self._start_warnings(info)}
                if info != expected:
                    raise PortalError("テストの条件(問題数・制限時間・再受験・期間など)が、確認したときと変わっています。")
            progress["sent"] = True  # ここから先の失敗は、始まっているかもしれない
            questions, _ = await self._walk(page)
            return {"status": IN_PROGRESS, "material_id": material_id, "quiz": {**info, "status": IN_PROGRESS},
                    "questions": [_public(q) for q in questions],
                    "unanswered": [q["question_id"] for q in questions if not q["answered"]]}
        try:
            return await self._run(op, progress if commit else None)
        except NotSent:
            raise
        except PortalError as e:
            if not progress["sent"]:
                raise
            raise PortalError(f"{e}\nテストは「実施中」になっている可能性があります。答えは提出されていません。"
                              "start_lms_quiz をもう一度呼ぶか、Ku-LMS の画面で続けてください。") from e

    @staticmethod
    def _start_warnings(info: dict) -> list[str]:
        warnings = ["始められるのは1問ずつ表示されるテストです。ほかの形のときは、始めた後は Ku-LMS の画面で続けることになります。"]
        if info["retake"] != "許可する":
            warnings.insert(0, f"受けられるのは1回だけです(再受験: {info['retake']})。")
        if info["time_limit"]:
            warnings.insert(0, f"制限時間があります({info['time_limit']})。始めると、やりとりの間も時間が進みます。"
                               "Ku-LMS の画面で直接受けるほうが安全です。")
        if info["deadline"] and datetime.fromisoformat(info["deadline"]) < now_jst():
            warnings.insert(0, "公開期間の終わりを過ぎています。")
        return warnings

    async def answer(self, material_id: str, course: str | None, answers: dict[str, str]) -> dict:
        """実施中のテストに答えを保存する(提出はしない)。保存した後にもう一度読んで、入っていることを確かめる。"""
        async def op():
            page, _ = await self._in_progress(material_id, course)
            _, problems = await self._walk(page, answers)
            page, info = await self._in_progress(material_id, course)
            questions, _ = await self._walk(page)
            now = {q["question_id"]: q for q in questions}
            for qid, wanted in answers.items():
                if qid not in now:
                    problems[qid] = "この question_id の問題はありません。start_lms_quiz の question_id を使ってください。"
                elif qid not in problems and (now[qid]["answer"] != _clean(wanted) or not now[qid]["answered"]):
                    problems[qid] = "保存した後に読み直しましたが、答えが入っていませんでした。"
            return {"status": IN_PROGRESS, "submitted": False, "material_id": material_id, "title": info["title"],
                    "saved": [qid for qid in answers if qid not in problems], "errors": problems,
                    "questions": [_public(q) for q in questions],
                    "unanswered": [q["question_id"] for q in questions if not q["answered"]],
                    "next_step": "まだ提出していません。全部の答えが入ったら、submit_lms_quiz で提出します(その前なら答えを変えられます)。"}
        return await self._run(op)

    async def submit(self, material_id: str, course: str | None, commit: bool = False,
                     expected: dict | None = None) -> dict:
        """実施中のテストを提出する。commit=False なら、保存されている答えを読んで返すだけ。
        確定時は、保存されている答えが確認したとき(expected)のままなのを確かめてから「提出」を押す。"""
        progress = {"sent": False}

        async def op():
            page, info = await self._in_progress(material_id, course)
            questions, _ = await self._walk(page)
            unanswered = [q["no"] for q in questions if not q["answered"]]
            if info["question_count"] is not None and info["question_count"] != len(questions):
                raise PortalError("開始画面の問題数と読み取った問題数が一致しません。Ku-LMS の画面で確認してください。")
            unreadable = [q["no"] for q in questions
                          if q["type"] != CHOICE or q["answered"] != (q["answer"] is not None)]
            warnings = []
            if unanswered:
                warnings.append(f"答えていない問題があります(No.{'、'.join(map(str, unanswered))})。")
            if unreadable:
                warnings.append(f"No.{'、'.join(map(str, unreadable))} の答えはこのツールでは読めません。Ku-LMS の画面で確認してください。")
            if info["retake"] != "許可する":
                warnings.append(f"提出した後は、答えを変えられません(再受験: {info['retake']})。")
            result = {"status": "preview", "material_id": material_id, "quiz": info,
                      "answers": [_public(q) for q in questions],
                      "warnings": warnings}
            if unreadable:
                message = "全問の解答を照合できないため、Ku-LMS の画面で確認・提出してください。"
                if commit:
                    raise PortalError(message)
                return {**result, "status": "blocked", "submitted": False, "next_step": message}
            pinned = _pinned(info, questions)
            if not commit:
                return {**result, "_pinned": pinned}
            if pinned != expected:
                raise PortalError("確認した後で受験条件・問題文・選択肢・解答のいずれかが変わったため、提出を中止しました。")
            after = await self._present(page, progress)
            # 提出前の状況と注意は、提出した後の結果に残さない(状況は status_after)
            del result["warnings"], result["quiz"]["status"], result["quiz"]["can_start"]
            return {**result, **await self._verify(material_id, course or info["course"]),
                    "page_text": _text(_soup(after).select_one("#cs_content"))[:1000] or None}
        return await self._run(op, progress if commit else None)

    async def _present(self, page: Page, progress: dict) -> str:
        """「提出」を押し、確認ダイアログが想定どおりのときだけ承認する。"""
        accepted: list[str] = []
        refused: list[str] = []

        async def on_dialog(dialog) -> None:
            if PRESENT_MESSAGE in dialog.message and not accepted:
                accepted.append(dialog.message)
                await dialog.accept()
            else:
                refused.append(dialog.message)
                await dialog.dismiss()

        progress["sent"] = True
        page.on("dialog", on_dialog)
        try:
            async with page.expect_navigation(wait_until="load", timeout=NAV_TIMEOUT_MS * 2):
                await page.evaluate("formPresent()")
                if refused and not accepted:
                    progress["sent"] = False
                    raise PortalError(f"想定と違う確認が出たため、提出を中止しました: {refused[0][:200]}")
        finally:
            page.remove_listener("dialog", on_dialog)
        return await self.portal._content(page)

    async def _verify(self, material_id: str, course: str) -> dict:
        """提出後に講義の画面を取り直し、テストの状況から提出できたかを決める。"""
        status = None
        try:
            info = await self.lms._resolve_course(course)
            for wait in (0, VERIFY_WAIT_S):  # 反映が遅れているだけかもしれないので、変わっていなければもう1回だけ見る
                await asyncio.sleep(wait)
                lessons = (await self.lms._course_page(info))["lessons"]
                status = next((m["status"] for x in lessons for m in x["materials"] if m["material_id"] == material_id), None)
                if status != IN_PROGRESS:
                    break
        except Exception as e:
            return {"status": "sent_unverified", "submitted": None, "status_after": None,
                    "next_step": f"「提出」は押しましたが、結果を確かめられませんでした({str(e)[:120]})。"
                                 "もう一度提出せずに、list_lms_materials で状況を確かめてください。"}
        if _is_done(status):
            return {"status": "submitted", "submitted": True, "status_after": status}
        if status == IN_PROGRESS:
            return {"status": "not_accepted", "submitted": False, "status_after": status,
                    "next_step": "まだ「実施中」のままなので、提出は受け付けられていないようです。page_text に理由があれば利用者に伝え、"
                                 "提出し直すかを利用者に確かめてから、confirm_token なしで確認からやり直してください。"}
        return {"status": "sent_unverified", "submitted": None, "status_after": status,
                "next_step": "「提出」は押しましたが、状況から提出できたと言い切れません。Ku-LMS の画面で確認してください。"}
