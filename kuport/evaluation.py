"""授業アンケート(成績メニュー → 授業評価回答 Kmd011)の一覧・設問・回答。

- 一覧で授業を押すと回答フォーム(Kmd01102)が開く。開くだけでは何も記録されない。
- 回答は「回答」ボタン → 確認ダイアログの OK で確定する。確定は Portal._run_once で実行し、失敗しても自動で再送しない。
  成否は一覧を開き直し、その授業の回答状況が「未回答」でなくなったかで確かめる。
- 要素 ID の j_idtNNN は変わるので、設問の表(funcForm:ansQuestList)の行番号と選択肢の順番で入力欄を特定する。
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from urllib.parse import unquote_plus

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Page

from .portal import LOGGED_OUT_TEXT, NAV_TIMEOUT_MS, LoginRequired, Portal, PortalError, SessionLost

LIST_CODE = "Kmd011"
UNANSWERED = "未回答"
CHOICE, TEXT, UNSUPPORTED = "選択", "記述", "未対応"
# 選択(radio)・記述(textarea)以外の入力欄と、入力できない欄。あれば対応していない形式とみなす
OTHER_INPUTS = "input:not([type='radio']):not([type='hidden']), select, input[disabled], textarea[disabled], textarea[readonly]"
# 送信の応答に付くエラーの印(ポータルの core.js の processSave が成否の判定に使っているもの)
FAILED_RE = re.compile(r'"(validationFailed|exceptionFlg|warningFlg)"\s*:\s*"?(?:true|1)\b')
UNSURE = ("「回答」を押しましたが、回答できたか確認できませんでした。送り直さずに、"
          "get_course_evaluations の pending で回答状況を確かめてください。")
VERIFY_WAIT_S = 5


class NotSent(PortalError):
    """「回答」を押す前に止まった(何も送っていないことが確実な)失敗。確認からすぐやり直せる。"""

# ------------------------------------------------------------------ 解析


def _clean(value: str | None) -> str:
    return re.sub(r"[\s　]+", " ", value or "").strip()


def _text(node: Tag | None) -> str:
    return _clean(node.get_text(" ")) if node else ""


def _norm(value: str) -> str:
    """選択肢・アンケート名の比較用。全角/半角と空白の違いを無視する。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value or ""))


def split_course(label: str) -> tuple[str | None, str]:
    m = re.match(r"([A-Z]\d{7})\s+(.*)", label)
    return (m[1], m[2]) if m else (None, label)


def parse_pending(html: str) -> dict:
    """授業評価回答の一覧。アンケート(学期)ごとに回答期間と、授業ごとの回答状況。"""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find(id="funcForm") or soup
    surveys = []
    for body in form.select("tbody[id$=':ansTaishoList_data']"):
        # 表の手前に「アンケート名 | 回答期間：… ～ …（あとN日）」の表がある
        title = body.find_previous("td", class_="tableTitlteLeft")
        period = _text(body.find_previous("td", class_="tableTitlteRight"))
        period = re.sub(r"^回答期間\s*[:：]\s*", "", period)
        courses = []
        for tr in body.find_all("tr", recursive=False):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 4:
                continue  # 「対象データがありません。」の行など
            code, name = split_course(_text(tds[0]))
            courses.append({"code": code, "name": name, "schedule": _text(tds[1]), "teachers": _text(tds[2]),
                            "status": _text(tds[3])})
        if courses:
            surveys.append({"survey": _text(title), "answer_period": period or None, "courses": courses})
    unanswered = sum(c["status"] == UNANSWERED for s in surveys for c in s["courses"])
    result: dict = {"unanswered": unanswered, "surveys": surveys}
    if not surveys and not re.search(r"対象の?データ(?:が存在しません|がありません)", form.get_text(" ")):
        result["note"] = "一覧を読み取れませんでした(データなしの表示もありません)。画面の作りが想定と違う可能性があります。"
    return result


def parse_form(html: str) -> dict:
    """回答フォーム。questions の no は画面の上から 1 始まり(表の行番号 + 1)。"""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find(id="funcForm") or soup
    body = form.find(id="funcForm:ansQuestList_data")
    if body is None:
        raise PortalError("授業アンケートの設問を読み取れませんでした。画面の作りが変わった可能性があります。")
    header = [_text(s) for s in form.select(".ansHeaderColRight .jugyo")]
    code, name = split_course(header[0] if header else "")
    deadline = form.select_one(".ansHeaderColLeft span.ansEndDatetime")
    questions = []
    for tr in body.find_all("tr", recursive=False):
        row = tr.get("data-ri")
        if row is None or not row.isdigit():
            raise PortalError("授業アンケートの設問を読み取れませんでした。画面の作りが変わった可能性があります。")
        radios = tr.select("input[type='radio']")
        areas = tr.select("textarea")
        question: dict = {
            "no": int(row) + 1,
            "question": _text(tr.select_one(".fr-box")),
            "required": tr.select_one(".sign.hissu") is not None,
        }
        # 1つの設問に入力欄が1組だけのときに限り、自動で入力できる
        if tr.select(OTHER_INPUTS) or (radios and areas) or len(areas) > 1 or len({r.get("name") for r in radios}) > 1:
            question["type"] = UNSUPPORTED
        elif radios:
            labels = {lb.get("for"): _text(lb) for lb in tr.select("label[for]")}
            options = [labels.get(r.get("id"), "") for r in radios]
            keys = [_norm(o) for o in options]
            if "" in keys or len(set(keys)) != len(keys):
                question["type"] = UNSUPPORTED  # 選択肢の文字で特定できない
            else:
                question["type"] = CHOICE
                question["options"] = options
                question["current"] = next((o for o, r in zip(options, radios) if r.has_attr("checked")), None)
        elif areas:
            question["type"] = TEXT
            limit = re.search(r"(\d+)\s*文字以内", unicodedata.normalize("NFKC", areas[0].get("placeholder") or ""))
            question["max_length"] = int(limit[1]) if limit else None
            # textarea の先頭の改行は HTML の決まりで値に含まれない
            saved = re.sub(r"^\n", "", areas[0].get_text().replace("\r\n", "\n"))
            question["current"] = saved if saved.strip() else None
        else:
            question["type"] = UNSUPPORTED
        questions.append(question)
    if not questions:
        raise PortalError("授業アンケートの設問を読み取れませんでした。画面の作りが変わった可能性があります。")
    return {
        "survey": _text(form.select_one(".ansHeaderTitle")),
        "code": code,
        "name": name,
        "teachers": header[1].strip("（）()") if len(header) > 1 else None,
        "deadline": _text(deadline) or None,
        "questions": questions,
    }


def _length(value: str) -> int:
    """ブラウザとサーバーの数え方での長さ。改行は CRLF で送られ、絵文字などは UTF-16 で2つ分になる。"""
    return len(value.replace("\n", "\r\n").encode("utf-16-le")) // 2


def plan_answers(form: dict, answers: dict[str, str]) -> list[dict]:
    """利用者の答え(設問番号 → 選択肢の文字 / 記述の文章)を設問と突き合わせ、送る内容を設問順に返す。
    答えを渡さなかった設問は、一時保存などで入っている今の値のまま送る。必須で空なら、まとめてエラーにする。"""
    given: dict[int, str] = {}
    errors: list[str] = []
    numbers = {q["no"] for q in form["questions"]}
    for key, value in answers.items():
        m = re.fullmatch(r"(?:問|設問|Q|No\.?)?(\d+)", _norm(str(key)), re.I)
        no = int(m[1]) if m else None
        if no not in numbers:
            errors.append(f"設問番号「{key}」はありません(1〜{max(numbers)})")
        elif no in given:
            errors.append(f"設問 {no} の答えが2回指定されています")
        else:
            given[no] = str(value)
    plan = []
    for q in form["questions"]:
        no, label = q["no"], f"設問 {q['no']}「{q['question'][:40]}」"
        if q["type"] == UNSUPPORTED:
            # 任意の設問でも、入っている値を確認に出せないまま送ることになるので止める
            errors.append(f"{label}は、このツールが対応していない形式です。このアンケートは Ku-Port の画面で回答してください")
            continue
        value = q["current"]
        if no in given:
            if q["type"] == CHOICE:
                value = next((o for o in q["options"] if _norm(o) == _norm(given[no])), None)
                if value is None:
                    errors.append(f"{label}に「{given[no]}」という選択肢はありません(選択肢: {' / '.join(q['options'])})")
                    continue
            else:
                value = given[no].replace("\r\n", "\n").replace("\r", "\n").strip() or None
        if q["type"] == TEXT and value and q["max_length"] and _length(value) > q["max_length"]:
            errors.append(f"{label}は {q['max_length']} 文字以内です(今は {_length(value)} 文字。改行と絵文字は2文字と数える)")
            continue
        if q["required"] and not value:
            errors.append(f"{label}は必須です")
            continue
        plan.append({"no": no, "question": q["question"], "type": q["type"], "answer": value,
                     "already_saved": no not in given and value is not None})
    if errors:
        raise PortalError("回答に問題があるため、何も送っていません。\n- " + "\n- ".join(errors))
    return plan


# ------------------------------------------------------------------ 画面の操作

# 一覧から授業コードに合う行を集める
_FIND_ROWS = """(code) => [...document.querySelectorAll("tbody[id$=':ansTaishoList_data']")].flatMap(body => {
    const titles = [...document.querySelectorAll('td.tableTitlteLeft')]
        .filter(t => t.compareDocumentPosition(body) & Node.DOCUMENT_POSITION_FOLLOWING);
    const survey = titles.length ? titles[titles.length - 1].textContent : '';
    return [...body.children].filter(tr => tr.children.length >= 4)
        .filter(tr => tr.children[0].textContent.trim().split(/\\s+/)[0] === code)
        .map(tr => ({survey, link: (tr.querySelector('a[id]') || {}).id || null, status: tr.children[3].textContent.trim()}));
})"""

# 画面に入っている値を設問の行ごとに読む(checked 属性ではなく、実際に送られる値)
_READ_VALUES = """() => [...document.getElementById('funcForm:ansQuestList_data').children].map(tr => {
    const radios = [...tr.querySelectorAll("input[type='radio']")];
    const area = tr.querySelector('textarea');
    return {row: Number(tr.dataset.ri), checked: radios.findIndex(r => r.checked), text: area ? area.value : null};
})"""

# 見えているダイアログ・通知の文
_READ_MESSAGES = """() => {
    const seen = e => e.getClientRects().length > 0;
    const texts = [...document.querySelectorAll('.ui-dialog, .ui-growl-item, .ui-messages, .ui-message')].filter(seen).map(e => {
        const body = e.querySelector('.ui-dialog-content') || e;
        return body.innerText.replace(/\\s+/g, ' ').trim();
    });
    return [...new Set(texts.filter(Boolean))];
}"""


class CourseEvaluation:
    def __init__(self, portal: Portal) -> None:
        self.portal = portal

    async def _find_row(self, page: Page, course_code: str, survey: str | None) -> dict:
        rows = await page.evaluate(_FIND_ROWS, course_code)
        if survey:
            rows = [r for r in rows if _norm(survey) in _norm(r["survey"])]
        if not rows:
            raise PortalError(
                f"回答期間中の授業アンケートに授業 {course_code}" + (f"(アンケート「{survey}」)" if survey else "")
                + " が見つかりません。get_course_evaluations の pending の code と survey を使ってください。"
            )
        if len(rows) > 1:
            names = "、".join(_clean(r["survey"]) for r in rows)
            raise PortalError(f"授業 {course_code} のアンケートが複数あります({names})。survey でどれかを指定してください。")
        return rows[0]

    async def _open_form(self, course_code: str, survey: str | None) -> tuple[Page, dict, str]:
        """回答フォームを開き、(ページ, 解析結果, 一覧での回答状況)を返す。"""
        page = await self.portal._grades_step(LIST_CODE)
        row = await self._find_row(page, course_code, survey)
        if not row["link"]:
            raise PortalError(f"授業 {course_code} のアンケートは開けません(回答状況: {row['status']})。")
        # アンケートが複数あると閉じている欄の中のこともあるので、クリックイベントを直接送る
        await page.locator(f"[id='{row['link']}']").dispatch_event("click")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + NAV_TIMEOUT_MS / 1000
        while loop.time() < deadline:
            html = await self.portal._content(page)
            if LOGGED_OUT_TEXT in html:
                raise SessionLost("ポータルから自動ログアウトされました。")
            if "funcForm:ansQuestList_data" in html:
                break
            await asyncio.sleep(0.2)
        else:
            raise PortalError(f"授業 {course_code} の回答フォームを開けませんでした(回答状況: {row['status']})。")
        await self.portal._wait_ajax_idle(page, 5_000)
        form = parse_form(await self.portal._content(page))
        if form["code"] != course_code:
            raise PortalError(f"開いたフォームの授業({form['code']})が、指定した授業({course_code})と違います。")
        if _norm(form["survey"]) != _norm(row["survey"]):
            raise PortalError(f"開いたフォームのアンケート({form['survey']})が、一覧のもの({_clean(row['survey'])})と違います。")
        return page, form, row["status"]

    async def pending(self) -> dict:
        return parse_pending(await self.portal.course_eval_pending())

    async def form(self, course_code: str, survey: str | None = None) -> dict:
        async def op():
            _, form, status = await self._open_form(course_code, survey)
            return {**form, "status": status}
        return await self.portal._run(op)

    async def _fill(self, page: Page, form: dict, plan: list[dict]) -> None:
        """画面に答えを入れ、実際に入った値を読み直して確かめる。"""
        rows = page.locator("[id='funcForm:ansQuestList_data'] > tr")
        options = {q["no"]: q.get("options") for q in form["questions"]}
        expected = {}
        for item in plan:
            row = rows.and_(page.locator(f"[data-ri='{item['no'] - 1}']"))
            if item["type"] == CHOICE:
                index = options[item["no"]].index(item["answer"]) if item["answer"] else -1
                if index >= 0:
                    # 本物の radio は見えない位置にあるので、要素の click() を直接呼ぶ(change も発火する)
                    await row.locator("input[type='radio']").nth(index).evaluate("r => r.click()")
                expected[item["no"]] = index
            else:
                await row.locator("textarea").fill(item["answer"] or "")
                await row.locator("textarea").dispatch_event("change")
                expected[item["no"]] = item["answer"] or ""
        await self.portal._wait_ajax_idle(page, 5_000)
        actual = {v["row"] + 1: v for v in await page.evaluate(_READ_VALUES)}
        for item in plan:
            value = actual.get(item["no"]) or {}
            got = value.get("checked") if item["type"] == CHOICE else value.get("text")
            if got != expected[item["no"]]:
                raise PortalError(f"設問 {item['no']} の答えを画面に入れられませんでした。")

    async def _press_answer(self, page: Page, state: dict) -> dict:
        """「回答」→ 確認ダイアログの OK を押す。state["pressed"] は、送った可能性があるかどうか。
        戻り値: failed(応答に付いていたエラーの印)、messages(その後に画面に出ている文)。"""
        button = page.locator("button.btnAnswer:visible")
        if await button.count() != 1:
            raise PortalError("「回答」ボタンが見つかりません。")
        source = await button.get_attribute("id")
        state["pressed"] = True
        await button.click()
        dialog = page.locator(".ui-confirm-dialog:visible")
        try:
            await dialog.first.wait_for(state="visible", timeout=10_000)
            if await dialog.count() != 1:
                raise PortalError("確認ダイアログが複数あります")
            message = _clean(await dialog.first.locator(".ui-confirm-dialog-message").inner_text())
        except Exception as e:
            raise PortalError(f"{UNSURE}(確認ダイアログが想定どおりに出ませんでした)") from e
        if "確定します" not in message:
            state["pressed"] = False  # 確認ダイアログは OK を押すまで何も送らない
            raise PortalError(f"想定と違う確認が出たので中止しました。画面の文:「{message}」")

        def is_answer(request) -> bool:
            return request.method == "POST" and f"javax.faces.source={source}" in unquote_plus(request.post_data or "")

        failed: list[str] = []
        messages: list[str] = []
        try:
            async with page.expect_response(lambda res: is_answer(res.request), timeout=NAV_TIMEOUT_MS) as info:
                await dialog.first.locator(".ui-confirmdialog-yes").click()
            failed = sorted({m[1] for m in FAILED_RE.finditer(await (await info.value).text())})
        except Exception:
            pass  # 応答を読めなくても、成否は一覧で確かめる
        try:
            await asyncio.sleep(0.5)
            await self.portal._wait_ajax_idle(page, 8_000)
            messages = await page.evaluate(_READ_MESSAGES)
        except Exception:
            pass  # 画面が切り替わる途中で読めないこともある
        return {"failed": failed, "messages": messages}

    async def submit(
        self, course_code: str, survey: str | None, answers: dict[str, str], *,
        commit: bool, expected: dict | None = None,
    ) -> dict:
        """commit=False なら送る内容を作るだけ。commit=True なら、確認時(expected)と同じ内容であることを確かめて回答する。
        「回答」を押す前に失敗したときは NotSent を出す。"""
        state = {"pressed": False}

        async def op():
            page, form, status = await self._open_form(course_code, survey)
            plan = plan_answers(form, answers)
            head = {k: form[k] for k in ("survey", "code", "name", "teachers", "deadline")}
            summary = {
                **head,
                "status": status,
                "answers": [{k: v for k, v in p.items() if k in ("no", "question", "answer") or (k == "already_saved" and v)}
                            for p in plan],
            }
            pinned = {**head, "status": status, "plan": plan, "options": [q.get("options") for q in form["questions"]]}
            if not commit:
                if status != UNANSWERED:
                    summary["warning"] = f"回答状況が「{status}」です。回答すると前の回答が置き換わる可能性があります。"
                return {**summary, "_pinned": pinned}
            if pinned != expected:
                raise PortalError("確認した後でアンケートの内容か回答状況が変わりました。")
            await self._fill(page, form, plan)
            pressed = await self._press_answer(page, state)
            return await self._verify(course_code, summary, pressed)

        if not commit:
            return await self.portal._run(op)
        try:
            return await self.portal._run_once(op)
        except PortalError as e:
            if state["pressed"]:
                raise
            raise NotSent(f"{e}\nまだ回答は送っていません。confirm_token なしで呼び直して、確認からやり直してください。") from e

    async def _status(self, course_code: str, survey: str) -> str | None:
        """一覧を開き直して、その授業の回答状況を読む(一覧になければ None)。"""
        # 回答できていないと入力途中のフォームが残り、メニューを押すと破棄の確認が出るので、トップを開き直す
        await self.portal._goto_top(for_menu=True, force=True)
        html = await self.portal._content(await self.portal._grades_step(LIST_CODE))
        return next((c["status"] for s in parse_pending(html)["surveys"] if _norm(s["survey"]) == _norm(survey)
                     for c in s["courses"] if c["code"] == course_code), None)

    async def _verify(self, course_code: str, summary: dict, pressed: dict) -> dict:
        """一覧の回答状況が変わったかを確かめる。はっきり成功と言えないときは、すべてエラーにして利用者に確認してもらう。"""
        said = f"\n画面のメッセージ:「{' / '.join(pressed['messages'])}」" if pressed["messages"] else ""
        if pressed["failed"]:
            said += f"\nポータルの応答にエラーの印がありました({', '.join(pressed['failed'])})。"
        try:
            status = await self._status(course_code, summary["survey"])
            if status == UNANSWERED and not pressed["failed"]:
                await asyncio.sleep(VERIFY_WAIT_S)  # 反映が遅れているだけかもしれないので、もう1回だけ見る
                status = await self._status(course_code, summary["survey"])
        except LoginRequired as e:
            raise LoginRequired(f"{UNSURE}{said}\n{e}") from e
        except Exception as e:
            raise PortalError(f"{UNSURE}{said}\n詳細: {str(e)[:300]}") from e
        if status == UNANSWERED:
            raise PortalError(f"「回答」を押しましたが、一覧ではまだ「{UNANSWERED}」です。少し待ってから get_course_evaluations の"
                              f" pending を見て、それでも未回答なら確認からやり直してください。{said}")
        # 前から回答済みだった授業は、状況が変わらないので一覧だけでは成否が分からない
        if not status or status == summary["status"] or "保存" in status or pressed["failed"]:
            raise PortalError(f"{UNSURE}(一覧の回答状況: {status or '見つかりません'}){said}")
        return {**summary, "status": status, "submitted": True, "messages": pressed["messages"]}
