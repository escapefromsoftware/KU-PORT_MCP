"""Ku-LMS(study.ns.kogakuin.ac.jp、富士通の学習管理システム)の課題一覧・お知らせの取得と解析。

- Ku-LMS も統合認証(SECIOSS)の SAML でログインする。Ku-Port と同じブラウザ・プロファイルを使い、
  Portal.open_sso で開いたあと、Ku-LMS 自身のログイン画面([ログイン] ボタン)を押して SAML に進む。
- 画面の URL には ";SID=..." のセッション ID が付き、各画面はこの SID を付けて開く。
- 画面の操作(Lms)と HTML の解析(parse_*)をこのファイルにまとめている。
- 課題一覧は、講義ごとの画面(授業別表示)を1つずつ開いて、済んでいないレポート/テスト/アンケートを集める。
  Ku-LMS の「課題一覧」画面はサーバーの応答に25秒ほどかかるが、講義の画面は1つ0.2〜0.5秒で開ける。
  集め方(種類・済んだ状態・公開終了を除く)は KU-LMS.fast(https://github.com/escapefromsoftware/KU-LMS.fast、
  MIT License)にならった。ただし同時に複数ログインはせず、1つのセッションで順番に開く。
  開く講義は、授業日程表(handbook.quarter_dates)から今のクォーターを決めて絞る。前回の取得で済んでいない課題が
  あった講義と、クォーターで分けられない講義(その他など)はいつも開き、7日に1度はすべての講義を開く。
  講義の画面が読めなかったときは「課題一覧」画面を読む(画面の読み方は KLPF(https://github.com/SAYUTIM/KLPF、
  MIT License)の課題リストアップ機能を参考にした)。
- 講義の画面(授業別表示)から、授業ごとの説明文(URL を含む)と教材(資料・レポートなど)を読む。
  資料の中身は「外部資料」(URL)か、Ku-LMS に置かれたファイルで、ファイルは KLPF の教材一括オープン機能と同じ
  /lms/srcsSrcl/downloadFile などにフォームを送って取り出す。
- レポートの提出は、提出画面のフォーム(rptc_form)に回答・ファイル・コメントを入れて送る。テスト・アンケートは
  資料と同じようには開かない(テストの開始・解答・提出は kuport/quiz.py が、確認の上で行う)。
"""

from __future__ import annotations

import asyncio
import copy
import html as html_lib
import json
import mimetypes
import re
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
import os
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import APIRequestContext, Page

from . import handbook
from .gdrive import Drive, download_name, is_drive_url, safe_name, save_bytes
from .portal import NAV_TIMEOUT_MS, ROOT, LoginRequired, NotSent, Portal, PortalError, manual_login_instructions
from .webprint import fingerprint_bytes
from .yoyaku import now_jst

HOST = "study.ns.kogakuin.ac.jp"
BASE = f"https://{HOST}"
TOP_URL = f"{BASE}/lms/"
SID_RE = re.compile(r";SID=(\w+)")
# 課題一覧で、学習支援センターの「講義」(数学・英語・物理の自習用テストが大量にある)を見分ける
LEARNING_SUPPORT = "学習支援センター"
NOTICE_LIMITS = (10, 20, 50, 100, 300, 1000)
# 教材種別のコード(kyozaiTitleLink の2番目の引数)
MATERIAL_TYPES = {"01": "資料", "02": "レポート", "03": "テスト", "04": "アンケート"}
OPENABLE_TYPES = ("01", "02")  # テスト・アンケートは開くと実施が始まることがあるので開かない
MATERIAL_FORMS = {"01": "srcl_form", "02": "rptc_form"}  # 教材の画面にあるはずのフォーム(直接開けたかの目印)
URL_RE = re.compile(r"https?://[^\s<>\"'（）()「」『』、，。]+")
REPORT_FILE_MAX = 20 * 1024 * 1024  # 提出ファイル1つあたり(画面の表示「20MBまで」)
REPORT_TOTAL_MAX = 100 * 1024 * 1024  # 合計(画面の表示「合計で100MBまで」)
# 課題一覧に出す教材の種類と、済んだとみなす状態(Ku-LMS の「課題一覧」画面の既定の条件と同じ)
TASK_KINDS = ("レポート", "テスト", "アンケート")
DONE_STATUSES = ("提出済", "実施済", "回答済", "評価済")
KIND_CODES = {"レポート": "02", "テスト": "03", "アンケート": "04"}
WEEKDAYS = "月火水木金土日"
# 講義の開講期 → クォーター。ここにない開講期(その他・集中など)の講義はいつも開く
TERM_QUARTERS = {"1Q": {1}, "2Q": {2}, "3Q": {3}, "4Q": {4}, "前期": {1, 2}, "後期": {3, 4}, "通年": {1, 2, 3, 4}}
QUARTER_LEAD = timedelta(days=14)  # 授業開始の2週間前から、そのクォーターの講義も開く
FULL_SCAN_EVERY = timedelta(days=7)  # これより前にすべての講義を開いたきりなら、もう一度すべて開く
STATE_PATH = ROOT / "downloads" / "lms_assignments_state.json"
ASSIGNMENTS_CACHE_SECONDS = 60  # 課題一覧・講義の画面を続けて読むときに使い回す秒数(KULMS_ASSIGNMENTS_CACHE_SECONDS で変更)
SESSION_KEEP_SECONDS = 1800  # ブラウザを閉じた後も、ログイン済みのセッションを使い回す秒数(KULMS_SESSION_KEEP_SECONDS で変更)
COURSE_PATH = "/lms/homeHoml/linkKougi"
MATERIAL_PATH = "/lms/corsColl/linkKyozaiTitle"
VERIFY_WAIT_S = 2.0  # レポートの提出後、画面が変わっていなければこの秒数だけ待ってもう1回見る
_monotonic = time.monotonic  # 控えの経過時間を測る時計(テストで差し替える)


def _env_seconds(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        return default


def assignments_cache_seconds() -> float:
    return _env_seconds("KULMS_ASSIGNMENTS_CACHE_SECONDS", ASSIGNMENTS_CACHE_SECONDS)


def session_keep_seconds() -> float:
    return _env_seconds("KULMS_SESSION_KEEP_SECONDS", SESSION_KEEP_SECONDS)


@dataclass
class _KeptSession:
    """ブラウザを閉じた後も使い回す Ku-LMS のセッション。メモリの中だけに置き、ファイルには書かない。"""
    sid: str
    cookies: list[dict]
    user_agent: str
    http: APIRequestContext | None = None  # 最初に使うときに作る。portal.close() で閉じたら None に戻す


def save_root() -> Path:
    """資料の保存先。KULMS_SAVE_DIR(例: 大学の Google ドライブの同期フォルダ G:/マイドライブ/Ku-LMS)、なければ downloads/lms。"""
    raw = os.getenv("KULMS_SAVE_DIR", "").strip()
    return Path(raw).expanduser() if raw else ROOT / "downloads" / "lms"


# ------------------------------------------------------------------ 解析


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _clean(value: str | None) -> str:
    return re.sub(r"[\s　]+", " ", value or "").strip()


def _text(node: Tag | None) -> str:
    return _clean(node.get_text(" ")) if node else ""


def academic_year(day: date) -> int:
    """年度(4月始まり)。"""
    return day.year if day.month >= 4 else day.year - 1


def active_quarters(dates: dict[int, dict[str, str]], day: date) -> set[int]:
    """day に開いておくクォーター: 授業開始の2週間前から、終わり(成績発表日)まで。"""
    return {q for q, d in dates.items()
            if date.fromisoformat(d["start"]) - QUARTER_LEAD <= day <= date.fromisoformat(d["end"])}


def _unique_courses(courses: list[dict]) -> list[dict]:
    """course_id がある講義を先頭1件にまとめる(週2回以上の講義はホームに同じ course_id のカードが複数並ぶため)。"""
    usable: list[dict] = []
    seen: set[str] = set()
    for c in courses:
        cid = c.get("course_id")
        if cid and cid not in seen:
            seen.add(cid)
            usable.append(c)
    return usable


def pick_courses(courses: list[dict], active: set[int] | None, keep: set[str]) -> tuple[list[dict], list[dict]]:
    """課題を集めるために開く講義と、開かない講義に分ける。active が None ならすべて開く。
    週2回以上の講義はホーム画面に同じ course_id のカードが複数並ぶため、先頭1件にまとめる。
    keep(前回済んでいない課題があった講義 ID)と、開講期でクォーターが決まらない講義はいつも開く。"""
    usable = _unique_courses(courses)
    if active is None:
        return usable, []
    opened, skipped = [], []
    for c in usable:
        quarters = TERM_QUARTERS.get(_clean(c.get("term")))
        if quarters is None or quarters & active or c["course_id"] in keep:
            opened.append(c)
        else:
            skipped.append(c)
    return opened, skipped


def course_assignments(page: dict, info: dict) -> list[dict]:
    """講義の画面(parse_course_page)から、済んでいないレポート・テスト・アンケート(公開終了を除く)を
    課題一覧(parse_assignments)と同じ形で取り出す。"""
    items = []
    day = info.get("day")
    period = info.get("period")
    slot = f"{day}{period.replace('限', '')}" if day and day != "その他" and period else ""
    for lesson in page.get("lessons", []):
        for m in lesson.get("materials", []):
            if m.get("kind") not in TASK_KINDS or m.get("status") in DONE_STATUSES or m.get("until") == "公開終了":
                continue
            until = m.get("until")
            deadline = parse_lms_datetime(until or "")
            if until and (d := re.match(r"(\d{4})/(\d{1,2})/(\d{1,2})\s+(?=\d)", until)):
                # 課題一覧の画面と同じ「2026/12/08 (火) 24:00」の形にそろえる
                try:
                    weekday = WEEKDAYS[date(*map(int, d.groups())).weekday()]
                    until = f"{until[:d.end()].rstrip()} ({weekday}) {until[d.end():]}"
                except ValueError:
                    pass
            items.append({
                "deadline": deadline.isoformat(timespec="minutes") if deadline else None,
                "deadline_text": until,
                "kind": m["kind"],
                "title": m.get("title"),
                "status": m.get("status"),
                "course": info["name"],
                "term": info.get("term"),
                # 課題一覧の画面と同じ「月1」の形(曜日のない「その他」の講義は空)
                "slot": slot,
                "teacher": info.get("teacher"),
                "material_id": m.get("material_id"),
                "material_type": KIND_CODES.get(m["kind"]),
            })
    return items


def _load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.tmp")
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass  # 状態の保存に失敗しても、取得済みの課題一覧自体はそのまま返す


def parse_lms_datetime(text: str) -> datetime | None:
    """「2026/12/06 (日) 23:59」→ datetime。「24:00」は翌日 0:00 として扱う。読めなければ None。"""
    m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})\D+?(\d{1,2}):(\d{2})", text or "")
    if not m:
        return None
    y, mo, d, h, mi = map(int, m.groups())
    try:
        extra = timedelta(days=h // 24)
        return datetime(y, mo, d, h % 24, mi) + extra
    except ValueError:
        return None


def parse_assignments(html: str) -> list[dict]:
    """課題一覧(klmsKlil)の表 → [{deadline, kind, title, status, course, term, slot, teacher, material_id, material_type}]。"""
    soup = _soup(html)
    table = soup.find("table", class_="lms-loga-table")
    if not table and "課題一覧" in soup.get_text() and re.search(r"(0件|該当する|ありません)", soup.get_text()):
        return []  # 済んでいない課題が1件もない
    if not table:
        raise PortalError("Ku-LMS の課題一覧の表が見つかりませんでした(画面が変わった可能性があります)。")
    items = []
    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 8:
            continue  # 見出し行
        link = tds[2].find("a")
        m = re.search(r"kyozaiTitleLink\(\s*'([^']*)'\s*,\s*'([^']*)'", (link.get("onclick") if link else "") or "")
        deadline_text = _text(tds[0])
        deadline = parse_lms_datetime(deadline_text)
        items.append({
            "deadline": deadline.isoformat(timespec="minutes") if deadline else None,
            "deadline_text": deadline_text if deadline_text not in ("", "-", "‐") else None,
            "kind": _text(tds[1]),
            "title": _text(link) or _text(tds[2]),
            "status": _text(tds[3]),
            "course": _text(tds[4]),
            "term": _text(tds[5]),
            "slot": _text(tds[6]),
            "teacher": _text(tds[7]),
            "material_id": m.group(1) if m else None,
            "material_type": m.group(2) if m else None,
        })
    return items


def parse_notice_list(html: str) -> dict:
    """お知らせ一覧(infrInfl)→ {total, items: [{notice_id, category, title, sender, published, until, unread, attachment}]}。"""
    soup = _soup(html)
    total = re.search(r"/\s*(\d+)件中", soup.get_text())
    table = next((t for t in soup.find_all("table") if t.find("th") and "タイトル" in _text(t.find("tr"))), None)
    items = []
    for tr in (table.find_all("tr") if table else []):
        tds = tr.find_all("td")
        if len(tds) < 6:
            continue
        a = tds[1].find("a")
        m = re.search(r"clickTitle\('([^']+)'", (a.get("onclick") if a else "") or "")
        until = _text(tds[4])
        items.append({
            "notice_id": m.group(1) if m else None,
            "category": _text(tds[0]),
            "title": _text(a) or _text(tds[1]),
            "sender": _text(tds[2]),
            "published": _text(tds[3]),
            "until": None if until in ("", "-") else until,
            "unread": bool(tds[1].find(attrs={"title": "未読"})),
            "attachment": bool(tds[5].find(attrs={"title": "添付ファイル"})),
        })
    return {"total": int(total.group(1)) if total else len(items), "items": items}


def parse_notice_detail(html: str) -> dict:
    """お知らせ詳細(infrInfr)の表(th → td)→ dict。本文は改行を残す。"""
    soup = _soup(html)
    table = soup.find("table", class_="lms-form-table")
    if not table:
        raise PortalError("Ku-LMS のお知らせ詳細が見つかりませんでした(画面が変わった可能性があります)。")
    fields: dict[str, str] = {}
    for th in table.find_all("th"):
        td = th.find_next_sibling("td")
        if not td:
            continue
        label = _text(th)
        if label == "内容":
            for br in td.find_all("br"):
                br.replace_with("\n")
            body = td.get_text("")
            fields[label] = "\n".join(_clean(line) for line in body.splitlines()).strip()
        else:
            fields[label] = _text(td)
    keys = {"発信者": "sender", "分類": "category", "発信日時": "sent", "更新日時": "updated", "タイトル": "title",
            "関連講義名": "course", "内容": "body", "添付ファイル": "attachments", "公開終了日時": "until"}
    out = {keys.get(k, k): v for k, v in fields.items() if v not in ("", "-")}
    if out.get("attachments") == "なし":
        out.pop("attachments")
    return out


def _multiline(node: Tag | None) -> str:
    """改行(<br>・段落)を残したテキスト。node は書き換える(解析専用のスープで使う)。"""
    if node is None:
        return ""
    for br in node.find_all("br"):
        br.replace_with("\n")
    for el in node.find_all(["p", "div", "li", "tr"]):
        el.append("\n")
    lines = [_clean(line) for line in node.get_text("").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _urls(node: Tag | None) -> list[str]:
    """リンク先と、本文にそのまま書かれた URL(重複なし、出てきた順)。"""
    found: list[str] = []
    if node is None:
        return found
    for a in node.find_all("a", href=True):
        if a["href"].startswith(("http://", "https://")):
            found.append(a["href"].strip())
    found += [u.rstrip(".,;:") for u in URL_RE.findall(node.get_text(" "))]
    return list(dict.fromkeys(found))


def _breadcrumb(soup: BeautifulSoup) -> list[str]:
    ul = soup.find("ul", class_="breadCrumb")
    items = [_text(li) for li in ul.find_all("li", recursive=False)] if ul else []
    return [x for x in dict.fromkeys(items) if x and x != "HOME"]


def parse_courses(html: str) -> list[dict]:
    """ホーム画面の講義一覧(曜日ごとのカード)→ [{course_id, name, day, period, term, teacher, available}]。"""
    soup = _soup(html)
    out = []
    for box in soup.find_all(class_="lms-daybox"):
        day = next(iter(box.stripped_strings), "")
        if not (day.endswith("曜日") or day == "その他"):
            continue  # 曜日ボックスの中の入れ子
        for card in box.find_all(class_="lms-card"):
            info = card.find(class_="courseCardInfo")
            term = _text(info.find(class_="term")) if info else ""
            period = _clean(info.get_text(" ").replace(term, "")) if info else ""
            user = card.find(class_="lms-carduser")
            for tag in user.find_all(class_="private2") if user else []:
                tag.decompose()  # 「利用不可」
            a = card.find("a", onclick=re.compile(r"formSubmit\("))
            m = re.search(r"formSubmit\('([^']+)'", a["onclick"]) if a else None
            out.append({
                "course_id": m.group(1) if m else None,
                "name": _text(card.find(class_="lms-cardname")),
                "day": day.replace("曜日", ""),
                "period": period or None,
                "term": term or None,
                "teacher": _text(user) or None,
                "available": bool(m),
            })
    return out


def parse_course_page(html: str) -> dict:
    """講義の画面(授業別表示)→ {course, lessons: [{title, date, until, attendance, description, urls, materials}]}。
    materials: [{material_id, kind(資料/レポート/テスト/アンケート), title, until, status, openable}]。"""
    soup = _soup(html)
    crumbs = _breadcrumb(soup)
    table = soup.find("table", class_="lms-corscoll-table")
    if not table:
        if "授業が登録されていません" in soup.get_text():
            return {"course": crumbs[-1] if crumbs else None, "lessons": []}
        raise PortalError("Ku-LMS の講義の画面(授業・教材)が読めませんでした(画面が変わった可能性があります)。")
    lessons = []
    for tr in table.find_all("tr", class_="accordionHeader"):
        tds = tr.find_all("td", recursive=False)
        lesson = {
            "title": _text(tr.find(class_="courseFolderName")) or _text(tds[0] if tds else None),
            "date": _nz(_text(tds[2])) if len(tds) > 2 else None,
            "until": _nz(_text(tds[1])) if len(tds) > 1 else None,
            "attendance": _nz(_text(tds[3])) if len(tds) > 3 else None,
            "description": "",
            "urls": [],
            "materials": [],
        }
        body = tr.find_next_sibling("tr")
        if body is not None and "kyozaiHidden" in (body.get("class") or []):
            inner = body.find("table")
            if inner is not None:
                inner = inner.extract()
                lesson["materials"] = _parse_material_rows(inner)
            lesson["urls"] = _urls(body)
            lesson["description"] = _multiline(body)
        lessons.append(lesson)
    return {"course": crumbs[-1] if crumbs else None, "lessons": lessons}


def _nz(value: str) -> str | None:
    return None if value in ("", "-", "‐", "－") else value


def _parse_material_rows(table: Tag) -> list[dict]:
    items = []
    for td in table.find_all("td", class_="kyozaititleCell"):
        row = td.parent
        cells = row.find_all("td")
        icon = td.find("i", title=True)
        oc = " ".join(a.get("onclick", "") for a in row.find_all("a", onclick=True))
        m = re.search(r"(?:kyozaiTitleLink|jisshiJyotaiLink)\(\s*'([^']+)'\s*,\s*'([^']*)'", oc)
        link = td.find("a", onclick=re.compile(r"kyozaiTitleLink"))
        items.append({
            "material_id": td.get("id") or (m.group(1) if m else None),
            "kind": icon["title"] if icon else MATERIAL_TYPES.get(m.group(2) if m else "", None),
            "title": _text(link) or _text(td),
            "until": _nz(_text(cells[-2])) if len(cells) >= 3 else None,
            "status": _text(cells[-1]) if len(cells) >= 3 else None,
            "openable": bool(link) and bool(m) and m.group(2) in OPENABLE_TYPES,
        })
    return items


def parse_material(html: str) -> dict:
    """資料の画面(srcsSrcl)→ {title, course, lesson, items: [{name, kind, type(link/file/reference), url|file_id, ...}]}。"""
    soup = _soup(html)
    form = soup.find(id="srcl_form")
    if not form:
        raise PortalError("Ku-LMS の資料の画面が読めませんでした(画面が変わった可能性があります)。")
    crumbs = _breadcrumb(soup)
    items = []
    for td in form.find_all("td", attrs={"data-label": "資料名"}):
        row = td.parent
        icon = td.find("i", title=True)
        cell = lambda label: _nz(_text(row.find("td", attrs={"data-label": label})))  # noqa: E731
        item: dict = {"name": _text(td), "kind": icon["title"] if icon else None, "status": cell("ステータス"),
                      "registered": cell("登録日"), "first_viewed": cell("初回参照日")}
        for a in td.find_all("a", onclick=True):
            oc = a["onclick"]
            if m := re.search(r"openWindow\('([^']+)'", oc):
                query = parse_qs(urlsplit(m.group(1)).query)
                item.update(type="link", url=(query.get("fileurl") or [None])[0])
                break
            if m := re.search(r"downloadFile\(\s*'([^']+)'\s*,\s*'([^']*)'", oc):
                item.update(type="file", file_id=m.group(1), syosai_id=m.group(2))
                break
            if m := re.search(r"openReference\(\s*'([^']+)'(?:\s*,\s*(true|false))?", oc):
                item.update(type="reference", file_id=m.group(1), office=m.group(2) == "true")
                break
        nxt = row.find_next_sibling("tr")
        if nxt is not None and "lms-Continued-tr" in (nxt.get("class") or []):
            desc = nxt.find("p") or nxt
            item["description"] = _multiline(desc) or None
            item["description_urls"] = _urls(desc)
        items.append(item)
    return {"title": crumbs[-1] if crumbs else None, "course": crumbs[0] if crumbs else None,
            "lesson": crumbs[1] if len(crumbs) > 2 else None, "items": items}


def lesson_folder(course_html: str, material_id: str | None = None, lesson: str | None = None) -> str | None:
    """講義の画面での授業(回)の順番を付けたフォルダ名(例: 「03 第2回 if文…」)。material_id を含む授業か、
    タイトルが lesson の授業を探す。見つからなければ None。"""
    for i, item in enumerate(parse_course_page(course_html)["lessons"], 1):
        if (material_id and any(m["material_id"] == material_id for m in item["materials"])) or (
                lesson and _clean(lesson) == item["title"]):
            return safe_name(f"{i:02d} {item['title']}")
    return None


def _shown(node: Tag | None) -> bool:
    return node is not None and not re.search(r"display\s*:\s*none", node.get("style") or "")


def parse_report(html: str) -> dict:
    """レポートの提出画面(rptsRptc)→ 提出期間・状況・課題文・回答方法・今の回答など。"""
    soup = _soup(html)
    form = soup.find(id="rptc_form")
    if not form:
        raise PortalError("Ku-LMS のレポートの画面が読めませんでした(画面が変わった可能性があります)。")
    crumbs = _breadcrumb(soup)
    fields: dict[str, str] = {}
    head = form.find("table", class_="lms-form-table")
    for th in head.find_all("th") if head else []:
        td = th.find_next_sibling("td")
        if td:
            fields[_text(th)] = _text(td)
    period = fields.get("提出期間", "")
    dates = re.findall(r"\d{4}/\d{1,2}/\d{1,2}\D+?\d{1,2}:\d{2}", period)
    deadline = parse_lms_datetime(dates[-1]) if dates else None
    subject = form.find(id="HTMLEditor_subject")
    text_box, file_box = form.find(id="text_input"), form.find(id="file_input")
    modes = [name for name, box in (("text", text_box), ("file", file_box)) if _shown(box)]
    answer = form.find("textarea", attrs={"name": "answer"})
    note = form.find("textarea", attrs={"name": "note"})
    existing, existing_ids = [], []
    if file_box is not None:
        for a in file_box.find_all("a"):
            fid = re.search(r"formDownload\('([^']+)'\)", a.get("onclick") or "")
            if _text(a):
                existing.append(_text(a))
                existing_ids.append(fid.group(1) if fid else None)
    return {
        "title": crumbs[-1] if crumbs else None,
        "course": crumbs[0] if crumbs else None,
        "lesson": crumbs[1] if len(crumbs) > 2 else None,
        "period": period or None,
        "deadline": deadline.isoformat(timespec="minutes") if deadline else None,
        "status": fields.get("状況"),
        "correction": fields.get("提出後の訂正"),
        "task": _multiline(subject),
        "task_urls": _urls(subject),
        "answer_modes": modes,  # text: 回答欄に書く / file: ファイルを付ける
        "current_answer": answer.get_text() if answer is not None and answer.get_text().strip() else None,
        "current_comment": note.get_text() if note is not None and note.get_text().strip() else None,
        "existing_files": existing,
        "existing_file_ids": existing_ids,  # 画面の[クリア](delFile)に渡す ID
        "max_files": len(form.find_all("input", attrs={"type": "file", "name": re.compile(r"^makeFile\[")})),
        "can_submit": bool(form.find("button", onclick=re.compile(r"repoSubmit"))),
        "message": _text(soup.find(class_="messageArea")) or None,
    }


_SUBJECT_RE = re.compile(r"var\s+subjectCon\s*=\s*'((?:[^'\\]|\\.)*)'\s*;")


def _decode_subject(raw: str) -> str:
    """単引用符の JavaScript 文字列を、スクリプトを実行せずに復元する。"""
    def to_json(m: re.Match[str]) -> str:
        token = m[0]
        if token == '"':
            return r'\"'
        if token == r"\'":
            return "'"
        if token.startswith(r"\x"):
            return r"\u00" + token[2:]
        return token

    # エスケープを一度だけ走査し、\\n (文字としての \n) と \n (改行) を区別する。
    body = re.sub(r'\\x[0-9a-fA-F]{2}|\\.|"', to_json, raw)
    task = json.loads('"' + body + '"')
    if re.search(r"[\ud800-\udfff]", task):
        raise ValueError("課題文に不完全なサロゲートペアがあります。")
    return urllib.parse.unquote(task, errors="strict")  # 画面の decodeURIComponent


def report_page_from_raw(html: str) -> str | None:
    """直接 HTTP で取ったレポートの画面に、ブラウザなら読み込み後のスクリプトがする書き換えを当てる:
    課題文(スクリプトの subjectCon)を HTMLEditor_subject に入れ、スクリプトが隠す回答欄(text_input/file_input)を
    display:none にする。課題文のスクリプトが見つからない形の画面なら None(ブラウザで開く)。"""
    m = _SUBJECT_RE.search(html)
    if not m:
        return None
    try:
        task = _decode_subject(m.group(1))
    except ValueError:
        return None  # 未対応のエスケープや壊れた文字列はブラウザで開き直す
    task = html_lib.unescape(task)  # 画面の $(input).html(...).text() で実体参照が戻る
    soup = _soup(html)
    box = soup.find(id="HTMLEditor_subject")
    if box is None:
        return None
    box.clear()
    box.append(BeautifulSoup(task, "html.parser"))
    for box_id in ("text_input", "file_input"):
        hide = re.compile(rf'^\s*\$\("#{box_id}"\)\.css\("display",\s*"none"\);', re.M)
        node = soup.find(id=box_id)
        if node is not None and hide.search(html):
            node["style"] = "display:none;" + (node.get("style") or "")
    return str(soup)


def form_fields(html: str, form_id: str) -> dict[str, str]:
    """フォーム form_id の送信内容(ブラウザの FormData と同じく、名前のある入力欄の値。チェックされていない
    チェックボックス・ラジオボタンとファイル・ボタンは入れない)。フォームがなければ PortalError。"""
    form = _soup(html).find("form", id=form_id)
    if form is None:
        raise PortalError(f"Ku-LMS の画面にフォーム {form_id} がありませんでした(画面が変わった可能性があります)。")
    fields: dict[str, str] = {}
    for el in form.find_all(["input", "select", "textarea"]):
        name = el.get("name")
        if not name or el.has_attr("disabled"):
            continue
        if el.name == "input":
            kind = (el.get("type") or "text").lower()
            if kind in ("file", "submit", "button", "image", "reset") or \
                    (kind in ("checkbox", "radio") and not el.has_attr("checked")):
                continue
            fields[name] = el.get("value", "on" if kind in ("checkbox", "radio") else "")
        elif el.name == "select":
            opt = el.find("option", selected=True) or el.find("option")
            fields[name] = (opt.get("value", opt.get_text()) if opt else "")
        else:
            fields[name] = el.get_text()
    return fields


class _NotOpenable(PortalError):
    """テスト・アンケートなど、このツールでは開かない種類の教材。"""


def _not_openable(material_id: str, kind: str) -> PortalError:
    if MATERIAL_TYPES.get(kind) == "テスト":
        return _NotOpenable(f"{material_id} はテストです。このツールでは開きません。受けるときは start_lms_quiz を使ってください"
                            "(始める前に、制限時間や再受験の可否を確認します)。")
    return _NotOpenable(f"{material_id} は{MATERIAL_TYPES.get(kind, 'テスト・アンケートなど')}です。開くと実施が始まることがあるので、"
                        "このツールでは開きません。Ku-LMS の画面で利用者が開いてください。")


def _same_text(value: str | None) -> str:
    """改行コードと Unicode の表現だけを揃え、字下げや改行の位置は維持する。"""
    return unicodedata.normalize("NFC", value or "").replace("\r\n", "\n").replace("\r", "\n")


def _is_done(status: str | None) -> bool:
    return bool(status) and status.startswith(DONE_STATUSES)


def report_state(info: dict) -> dict:
    """レポートの画面(parse_report)から、いま Ku-LMS に出ている内容を取り出す。
    確認してから確定するまでに変わっていないかと、提出で変わったかを比べるのに使う。"""
    status = info["status"]
    return {
        "files": [[name, fid] for name, fid in zip(info["existing_files"], info["existing_file_ids"])],
        "answer": _same_text(info["current_answer"]),
        "comment": _same_text(info["current_comment"]),
        "period": info["period"],
        "deadline": info["deadline"],
        "correction": info["correction"],
        # 確認画面を開いただけで「未参照」が「未提出」になることがある。
        "status": "未提出" if status == "未参照" else status,
        "done": _is_done(status),
    }


def judge_submission(before: dict, after_info: dict, names: list[str], replace: bool, answer: str | None,
                     comment: str | None) -> tuple[bool | None, str]:
    """提出後に開き直した画面から (提出できたか, 理由) を決める。送った内容がそのまま出ていて「提出済」なら True、
    提出前と何も変わっていなければ False、どちらとも言えなければ None。"""
    after = report_state(after_info)
    missing = []
    if names:
        wanted = names if replace else [name for name, _ in before["files"]] + names
        old_ids = {fid for _, fid in before["files"]}
        ids = [fid for _, fid in after["files"]]
        if sorted(map(_same_text, wanted)) != sorted(_same_text(name) for name, _ in after["files"]):
            missing.append("ファイル")
        elif replace and (None in ids or old_ids & set(ids)):
            missing.append("ファイル")  # 同じ名前でも、前に出したファイルのままなら置き換わっていない
    if answer is not None and after["answer"] != _same_text(answer):
        missing.append("回答")
    if not missing and after["done"]:
        if comment is not None and after["comment"] != _same_text(comment):
            return None, "送ったファイル・回答は出ていますが、コメントは画面で確かめられませんでした。"
        return True, "提出後の画面に、送った内容がそのまま出ています。"
    if missing and after == before:
        return False, "提出後の画面が、提出前と変わっていません。"
    if missing:
        return None, f"提出後の画面の{'・'.join(missing)}が、送った内容と一致しません。"
    return None, f"送った内容は出ていますが、状況が「{after_info['status']}」です。"


def check_upload(file_path: str) -> Path:
    raw = (file_path or "").strip().strip('"')
    if raw.startswith(("\\\\", "//")):
        raise PortalError("ネットワーク上のパス(\\\\サーバー\\共有)は使えません。この PC のファイルを指定してください。")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise PortalError(f"ファイルはフルパスで指定してください: {file_path}")
    path = path.resolve()
    if not path.is_file():
        raise PortalError(f"ファイルが見つかりません: {file_path}")
    size = path.stat().st_size
    if size == 0 or size > REPORT_FILE_MAX:
        raise PortalError(f"{path.name} の大きさが範囲外です({size} バイト。1 バイト〜20MB)。")
    return path


# ------------------------------------------------------------------ 画面操作


class Lms:
    def __init__(self, portal: Portal) -> None:
        self.portal = portal
        self._course_html: str | None = None  # _open_material で最後に開いた講義の画面
        # 教材 ID → 講義 ID(「課題一覧」画面から分かったものは講義名。どちらも find_course で引ける)。課題一覧の画面はサーバーの応答に25秒ほどかかるので、一度分かった講義は講義の画面から開く
        self._course_of: dict[str, str] = {}
        # (SID, ブラウザ起動時刻)。ブラウザを開き直すまで Ku-LMS のセッションを使い回す
        self._sid_cache: tuple[str, float] | None = None
        # (講義一覧, ブラウザ起動時刻)。講義 ID の解決に使い回す(courses() 自体は毎回最新を取る)
        self._courses_cache: tuple[list[dict], float] | None = None
        self.assignments_info: dict = {}  # 最後の assignments() をどう集めたか
        # (課題一覧, assignments_info, ブラウザ起動時刻, 取った時刻)。続けて条件を変えて呼ばれたとき用の短い間の控え
        self._assignments_cache: tuple[list[dict], dict, float, float] | None = None
        self._assignments_with_support = False  # 控えの課題一覧に、学習支援センターの講義も入っているか
        self._crawled_at: float | None = None  # 最後の巡回で使った講義の画面のうち、いちばん古いものを取った時刻
        # 講義 ID → (解析した講義の画面, 取った時刻)。課題一覧・変更の確認・資料の一括保存が続けて同じ画面を読むとき用
        self._pages: dict[str, tuple[dict, float]] = {}
        # (SID, 講義 ID, 画面の HTML, 取った時刻)。Ku-LMS は「いま開いている講義」をセッションに1つだけ持つ。
        # 同じ講義の教材を続けて開くときは、講義の画面を開き直さない(同じ理由で、講義の画面を並列に取ってはいけない)
        self._at_course: tuple[str | None, str, str, float] | None = None
        self._kept: _KeptSession | None = None
        self._last_ok = 0.0  # Ku-LMS が最後に正常に応えた時刻
        hooks = getattr(portal, "before_close", None)
        if hooks is not None:
            hooks.append(self._keep_session)

    async def _keep_session(self) -> None:
        """ブラウザを閉じる直前に、ログイン済みの Cookie と SID を控える。次の呼び出しで起動と統合認証を省ける。"""
        kept, self._kept = self._kept, None  # 途中で失敗したら控えなし(次はログインし直す)にする
        if session_keep_seconds() <= 0:
            return
        if kept is not None:
            if kept.http is not None:
                kept.cookies = (await kept.http.storage_state())["cookies"]
                kept.http = None
            self._kept = kept
            return
        sid, page = self._cached_sid(), self.portal._page
        if not sid or page is None or page.is_closed():
            return
        keys = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
        cookies = [{k: c[k] for k in keys if k in c} for c in await page.context.cookies(TOP_URL)]
        self._kept = _KeptSession(sid, cookies, await page.evaluate("navigator.userAgent"))
        self._sid_cache = None

    def _forget_session(self) -> None:
        self._sid_cache = self._kept = self._at_course = None

    def _current_sid(self) -> str | None:
        """今使っているセッションの SID(ブラウザのもの、なければ控えたもの)。切れて忘れた後は None。"""
        return self._cached_sid() or (self._kept.sid if self._kept else None)

    async def _sender(self, sid: str) -> APIRequestContext:
        """sid のセッションの Cookie を持つ HTTP の送り手。"""
        kept = self._kept
        if kept is not None and kept.sid == sid:
            if kept.http is None:
                kept.http = await self.portal.http_context(kept.cookies, kept.user_agent)
            return kept.http
        return (await self.portal._start()).context.request

    async def _session(self) -> tuple[str, APIRequestContext]:
        """直接 HTTP を送るための (SID, 送り手)。開いているブラウザ → 控えたセッション → ログイン の順に使う。"""
        if self._cached_sid() is None and self._kept is not None:
            if _monotonic() - self._last_ok < session_keep_seconds():
                return self._kept.sid, await self._sender(self._kept.sid)
            self._forget_session()  # 長く空いたので、切れているかもしれないものは使わない
        page = await self.portal._start()
        sid = self._cached_sid()  # ブラウザを起動し直したときは None になる
        if not sid:
            page = await self._sso_login()
            sid = self._sid(page)
        return sid, page.context.request

    def _cached_sid(self) -> str | None:
        if self._sid_cache and self._sid_cache[1] == self.portal._started_at:
            return self._sid_cache[0]
        return None

    def _set_sid(self, sid: str) -> str:
        self._sid_cache = (sid, self.portal._started_at)
        self._kept = None
        self._last_ok = _monotonic()
        return sid

    @staticmethod
    def _is_lms_error(url: str, status: int = 200) -> bool:
        return status >= 400 or "lginLgir" in url or "/error/" in url or "secioss" in url

    async def _sso_login(self) -> Page:
        """Ku-LMS に統合認証でログインし、SID を記録してページを返す。"""
        for attempt in range(2):
            page = await self.portal.open_sso(TOP_URL, HOST)
            if "lginLgir" in page.url or "/error/" in page.url:
                if "/error/" in page.url:
                    page = await self.portal.open_sso(TOP_URL, HOST)
                button = page.locator("form[action*='gakuninForward'] [name='loginButton']")
                if await button.count():
                    await button.first.click()
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 30
                while loop.time() < deadline:
                    if HOST in page.url and "lginLgir" not in page.url and "/error/" not in page.url and SID_RE.search(page.url):
                        break
                    if "secioss" in page.url and await page.locator(
                        "#username_input:visible, input[type='password']:visible"
                    ).count():
                        break
                    await asyncio.sleep(0.1)
            if HOST in page.url and "lginLgir" not in page.url and "/error/" not in page.url and (m := SID_RE.search(page.url)):
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT_MS)
                except Exception:
                    pass
                self._set_sid(m.group(1))
                return page
            if attempt == 0:
                await self.portal._goto_top(for_menu=True, force=True)  # Ku-Port 経由で SECIOSS にログインしてから、もう一度開く
        raise LoginRequired(f"Ku-LMS にログインできませんでした(現在: {page.url})。" + manual_login_instructions())

    async def _hand_over(self, page: Page) -> None:
        """控えたセッションがあれば、開き直したブラウザに Cookie を渡して引き継ぐ(統合認証をやり直さずに済む)。
        使えるかどうかは、このあと _logged_in_page がホームを開いて確かめる。"""
        kept = self._kept
        if kept is None or self._cached_sid() or _monotonic() - self._last_ok >= session_keep_seconds():
            return
        try:
            cookies = (await kept.http.storage_state())["cookies"] if kept.http else kept.cookies
            await page.context.add_cookies(cookies)
        except Exception:
            return  # 渡せなければ、これまでどおりログインし直す
        self._kept, self._sid_cache = None, (kept.sid, self.portal._started_at)

    async def _logged_in_page(self) -> Page:
        """Ku-LMS にログインしたページを返す。既存の SID が生きていれば SSO をやり直さない。"""
        page = await self.portal._start()
        self._at_course = None
        await self._hand_over(page)
        sid = self._cached_sid()
        if sid:
            # 古い URL・DOM だけでは SID が有効か分からない。すでに LMS にいても、
            # ホームへの要求で確認してから画面操作を始める(無効なら下で SSO をやり直す)。
            try:
                await page.goto(f"{BASE}/lms/homeHoml/;SID={sid}", wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                if HOST in page.url and not self._is_lms_error(page.url) and (m := SID_RE.search(page.url)):
                    self._set_sid(m.group(1))
                    return page
            except Exception:
                pass
            self._sid_cache = None
        return await self._sso_login()

    async def _request(self, method: str, path: str, form: dict | None = None,
                       timeout: int = NAV_TIMEOUT_MS, relogin: bool = True) -> tuple[str, str]:
        """ブラウザと同じ Cookie・SID で Ku-LMS に直接 HTTP リクエストを送る。セッション切れなら1回ログインし直す
        (relogin=False ならログインし直さず、SID を忘れて PortalError にする)。"""
        if path not in (COURSE_PATH, MATERIAL_PATH):
            self._at_course = None  # ほかの画面に移るので、「いま開いている講義」は当てにしない
        for attempt in range(2 if relogin else 1):
            sid, http = await self._session()
            url = f"{BASE}{path};SID={sid}"
            if method == "GET":
                resp = await http.get(url, timeout=timeout)
            else:
                resp = await http.post(url, form=form or {}, timeout=timeout)
            if not self._is_lms_error(resp.url, resp.status):
                self._last_ok = _monotonic()
                return await resp.text(), resp.url
            self._forget_session()
            if attempt == 1 or not relogin:
                raise PortalError(f"Ku-LMS の画面を開けませんでした(HTTP {resp.status}, {resp.url.split(';')[0]})。")
        raise PortalError("Ku-LMS の画面を開けませんでした。")

    async def _request_pair(self, first: tuple[str, str, dict | None], second: tuple[str, str, dict | None],
                            timeout: int = NAV_TIMEOUT_MS) -> tuple[str, str]:
        """1回目でサーバー側の検索条件を初期化し、2回目で中身を取る組を送る。2回目の途中でセッションが切れたら、
        新しいセッションには検索条件がないので、2回目だけを送り直さずに組ごとやり直す(ログインし直すのは1回目)。"""
        for attempt in range(2):
            html1, _ = await self._request(*first)
            try:
                html2, _ = await self._request(*second, timeout=timeout, relogin=False)
            except PortalError:
                if attempt == 0 and self._current_sid() is None:
                    continue  # セッション切れ(SID を忘れた)。次の1回目でログインし直す
                raise
            return html1, html2
        raise PortalError("Ku-LMS のセッションが続けて切れたため、読み取れませんでした。")

    @staticmethod
    def _sid(page: Page) -> str:
        m = SID_RE.search(page.url)
        if not m:
            raise PortalError("Ku-LMS のセッション ID が見つかりませんでした。")
        return m.group(1)

    async def _goto(self, page: Page, path: str, wait_for: str | None = None) -> str:
        """SID を付けて path を開く。wait_for(CSS セレクタ)があれば、それが現れるまで待つ
        (課題一覧などは読み込み後に JavaScript で表を描くため)。"""
        await page.goto(f"{BASE}{path};SID={self._sid(page)}", wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        if "/error/" in page.url or "lginLgir" in page.url:
            raise PortalError(f"Ku-LMS の画面を開けませんでした(現在: {page.url.split(';')[0]})。")
        if wait_for:
            # 課題一覧の表は、読み込み後の通信(サーバーの応答に25秒ほどかかる)で描かれるので、表そのものを待つ
            try:
                await page.wait_for_selector(wait_for, state="attached", timeout=60_000)
            except Exception:
                pass  # 0件のときなど表が出ない画面もあるので、解析側で判断する
        return await self.portal._content(page)

    async def _eval_nav(self, page: Page, script: str, url_part: str, wait_for: str | None = None) -> str:
        """画面の JavaScript(フォーム送信)を実行し、url_part を含む画面に移るまで待って HTML を返す。"""
        async with page.expect_navigation(url=re.compile(re.escape(url_part)), wait_until="domcontentloaded",
                                          timeout=NAV_TIMEOUT_MS):
            await page.evaluate(script)
        if wait_for:
            try:
                await page.wait_for_selector(wait_for, state="attached", timeout=15_000)
            except Exception:
                pass
        return await self.portal._content(page)

    async def assignments(self, full_check: bool = False, include_learning_support: bool = False) -> list[dict]:
        """済んでいない課題。講義の画面を順に開いて集める(full_check=True なら「課題一覧」画面を読む)。
        どう集めたかは self.assignments_info に残す。
        学習支援センターの自習用の講義は、include_learning_support=True のときだけ開く。
        直前(既定 60 秒以内、KULMS_ASSIGNMENTS_CACHE_SECONDS で変更。0 で使わない)に取った一覧があれば、それを返す
        (full_check=True のときは使わない。レポートを提出したら捨てる)。"""
        ttl = assignments_cache_seconds()
        cached = self._assignments_cache
        if not full_check and ttl > 0 and cached and cached[2] == self.portal._started_at \
                and (self._assignments_with_support or not include_learning_support):
            age = _monotonic() - cached[3]
            if 0 <= age < ttl:
                self.assignments_info = {**cached[1], "cached": True, "cache_age_s": round(age, 1)}
                return copy.deepcopy(cached[0])
        self._crawled_at = None
        items = await self._assignments_fresh(full_check, include_learning_support)
        # 使い回した講義の画面があれば、その画面を取った時刻から数える(古い内容を二重に延ばさない)
        self._assignments_cache = (copy.deepcopy(items), dict(self.assignments_info), self.portal._started_at,
                                   _monotonic() if self._crawled_at is None else self._crawled_at)
        self._assignments_with_support = include_learning_support or self.assignments_info.get("source") != "courses"
        return items

    async def _assignments_fresh(self, full_check: bool, include_learning_support: bool) -> list[dict]:
        async def op():
            if not full_check:
                try:
                    return await self._crawl_assignments(include_learning_support)
                except LoginRequired:
                    raise
                except Exception as e:  # 講義の画面が読めなければ、遅いが確実な「課題一覧」画面に切り替える
                    reason = f"{type(e).__name__}: {e}"
            else:
                reason = None
            items = await self._assignment_list()
            await self._update_assignment_state(items)
            self.assignments_info = {"source": "assignment_list", "fallback_reason": reason}
            return items
        return await self.portal._run(op)

    async def _assignment_list(self) -> list[dict]:
        """Ku-LMS の「課題一覧」画面(サーバーの応答に25秒ほどかかる)。"""
        # まず画面の初期 HTML を取ってサーバー側の検索条件を初期化してから、表の中身を直接 POST で取る
        outer_html, table_html = await self._request_pair(
            ("GET", "/lms/klmsKlil/", None),
            ("POST", "/lms/klmsKlal/index", {
                "sortKey": "1", "page": "1", "limit": "1000",
                "findJokenChangeFlg": "false", "kyosycdList": "", "zumiNozoku": "",
            }),
            timeout=60_000,
        )
        items = parse_assignments(outer_html + "\n" + table_html)
        self._remember(items)
        return items

    async def _update_assignment_state(self, items: list[dict]) -> None:
        """全件確認・フォールバックで見つけた未完了課題の講義も、次回の巡回対象に残す。"""
        year = academic_year(now_jst().date())
        state = _load_state()
        if state.get("year") != year:
            state = {}
        raw_keep = state.get("open_courses")
        keep = {c for c in raw_keep if isinstance(c, str)} if isinstance(raw_keep, list) else set()
        pending = [a for a in items if a.get("kind") in TASK_KINDS
                   and a.get("status") not in DONE_STATUSES and a.get("deadline_text") != "公開終了"]
        unresolved = False
        if pending:
            try:
                courses = await self._fetch_courses()
            except Exception:
                # 課題一覧は取得できているので返す。次回は全講義を巡回して講義 ID を確かめ直す。
                courses = []
                unresolved = True
            for item in pending:
                name = _clean(item.get("course"))
                # 課題一覧の course は講義名。名前を ID として保存しない。
                # 同名講義は候補をすべて残し、取りこぼしを防ぐ。
                matches = {c["course_id"] for c in courses
                           if c.get("course_id") and name and _clean(c.get("name")) == name}
                keep.update(matches)
                if not matches:
                    unresolved = True
        _save_state({
            "year": year,
            # 課題一覧の取得では、週次の全講義巡回の日時を進めない。
            "full_scan_at": None if unresolved else state.get("full_scan_at"),
            "open_courses": sorted(keep),
        })

    async def _crawl_assignments(self, include_learning_support: bool = False) -> list[dict]:
        """講義の画面を1つずつ開いて、済んでいない課題を集める。"""
        now = now_jst()
        year = academic_year(now.date())
        state = _load_state()
        if state.get("year") != year:
            state = {}
        try:
            dates = await handbook.quarter_dates(year)
        except Exception:
            dates = None
        active = active_quarters(dates, now.date()) if dates else None
        last_full_raw = state.get("full_scan_at")
        last_full_dt = None
        if isinstance(last_full_raw, str):
            try:
                parsed = datetime.fromisoformat(last_full_raw)
                if parsed.tzinfo is None:
                    last_full_dt = parsed
            except ValueError:
                pass
        # 日程表が読めない・春休み等で active が空・初回・7日以上経過のいずれかなら全講義を開く
        full = not active or last_full_dt is None or now - last_full_dt >= FULL_SCAN_EVERY
        raw_keep = state.get("open_courses")
        keep = {c for c in raw_keep if isinstance(c, str)} if isinstance(raw_keep, list) else set()
        courses = await self._fetch_courses()
        if not any(c.get("course_id") for c in courses):
            raise PortalError("Ku-LMS の講義一覧が読めませんでした。")
        support = {c["course_id"] for c in _unique_courses(courses) if LEARNING_SUPPORT in c["name"]}
        opened, skipped = pick_courses([c for c in courses if c.get("course_id") not in support],
                                       None if full else active, keep)
        if include_learning_support and support:
            wanted = support | {c["course_id"] for c in opened}
            opened = [c for c in _unique_courses(courses) if c["course_id"] in wanted]
        items: list[dict] = []
        open_courses = []
        self._crawled_at = _monotonic()
        for info in opened:
            page = await self._course_page(info, reuse=True)
            self._crawled_at = min(self._crawled_at, self._pages[info["course_id"]][1])
            found = course_assignments(page, info)
            # 公開中の未完了課題がある間は、期限が過ぎても次回の巡回対象に残す。
            if found:
                open_courses.append(info["course_id"])
            items.extend(found)
        _save_state({
            "year": year,
            "full_scan_at": now.isoformat(timespec="minutes") if full else last_full_raw,
            "open_courses": open_courses,
        })
        self.assignments_info = {
            "source": "courses",
            "full_scan": full,
            "active_quarters": sorted(active) if active else None,
            "courses_checked": len(opened),
            "courses_skipped": len(skipped),
            "learning_support_checked": include_learning_support,
        }
        return items

    async def _link_course(self, course_id: str) -> str:
        """講義の画面を開いて HTML を返す(ブラウザの画面は切り替えない)。"""
        self._at_course = None
        html, _ = await self._request("POST", COURSE_PATH, form={"kougiId": course_id, "groupId": ""})
        self._at_course = (self._current_sid(), course_id, html, _monotonic())
        return html

    def _still_at(self, course_id: str) -> str | None:
        """今のセッションで最後に開いた講義が course_id で、取ってから間もなければ、その画面の HTML。"""
        at = self._at_course
        if at and at[:2] == (self._current_sid(), course_id) and _monotonic() - at[3] < assignments_cache_seconds():
            return at[2]
        return None

    async def _course_page(self, info: dict, reuse: bool = False) -> dict:
        """講義の画面を取って解析する。reuse=True なら、少し前(課題一覧の控えと同じ秒数以内)に取った画面を使う。"""
        cid = info["course_id"]
        kept = self._pages.get(cid)
        if reuse and kept and _monotonic() - kept[1] < assignments_cache_seconds():
            return copy.deepcopy(kept[0])
        html = await self._link_course(cid)
        page = parse_course_page(html)
        self._pages[cid] = (copy.deepcopy(page), _monotonic())
        for lesson in page["lessons"]:
            for mat in lesson["materials"]:
                if mat.get("material_id"):
                    self._course_of[mat["material_id"]] = info["course_id"]
        return page

    async def course_pages(self, day: date) -> list[tuple[dict, dict]]:
        """day のクォーターの講義と、済んでいない課題がある講義の画面をすべて開いて [(講義, 画面)] を返す。
        学習支援センターの自習用の講義は除く。講義の days は、授業がある曜日(週2回以上の講義は複数)。"""
        async def op():
            try:
                dates = await handbook.quarter_dates(academic_year(day))
            except Exception:
                dates = None
            courses = await self._fetch_courses()
            if not any(c.get("course_id") for c in courses):
                raise PortalError("Ku-LMS の講義一覧が読めませんでした。")
            # 日程表が読めない・休みの期間で当てはまるクォーターがないときは、すべて開く
            state = _load_state()  # 課題一覧を集めたときの記録
            keep = state.get("open_courses") if state.get("year") == academic_year(day) else None
            opened, _ = pick_courses(courses, (active_quarters(dates, day) if dates else None) or None,
                                     set(keep) if isinstance(keep, list) else set())
            return [({**info, "days": {c["day"] for c in courses if c.get("course_id") == info["course_id"]}},
                     await self._course_page(info, reuse=True)) for info in opened if LEARNING_SUPPORT not in info["name"]]
        return await self.portal._run(op)

    async def save_day(self, day: date, weekday: str, download_dir: Path, budget_s: float) -> dict:
        """授業日が day の授業(回)の資料をまとめて保存する。budget_s 秒を過ぎるか、ログインが必要になるか
        (login_required に案内を入れる)、保存先に書き込めなかったら(save_error)、そこでやめて残りを remaining に入れて返す。
        開くだけで「参照済」になるので、保存できないと分かった後は資料を開かない。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget_s
        stamp = day.strftime("%Y/%m/%d")
        lessons, undated, remaining = [], [], []
        stop: dict[str, str] = {}  # 途中でやめる理由

        def stops(e: PortalError) -> bool:
            """続けても失敗する失敗なら、理由を stop に入れる。"""
            cause = e.__cause__
            if isinstance(e, LoginRequired):
                stop["login_required"] = str(e)
            elif isinstance(cause, OSError) and not isinstance(cause, (TimeoutError, ConnectionError)):
                stop["save_error"] = str(e)[:300]  # 容量不足・ドライブが外れたなど(通信の失敗も OSError の仲間なので除く)
            return bool(stop)

        for info, page in await self.course_pages(day):
            today = [x for x in page["lessons"] if x["date"] == stamp]
            if not today and weekday in info["days"]:
                unseen = [{"material_id": m["material_id"], "lesson": x["title"], "title": m["title"]}
                          for x in page["lessons"] for m in x["materials"]
                          if m["kind"] == "資料" and m["openable"] and m["status"] == "未参照"]
                undated.append({"course": info["name"], "course_id": info["course_id"], "unviewed": unseen[-10:]})
            for lesson in today:
                out: dict = {"course": info["name"], "course_id": info["course_id"], "lesson": lesson["title"],
                             "saved": [], "errors": [], "links": []}
                out["tasks"] = [{k: m[k] for k in ("kind", "title", "until", "status", "material_id")}
                                for m in lesson["materials"] if m["kind"] in TASK_KINDS]
                lessons.append(out)
                for m in lesson["materials"]:
                    if m["kind"] != "資料" or not m["openable"]:
                        continue
                    left = {"course": info["course_id"], "material_id": m["material_id"], "title": m["title"]}
                    if stop or loop.time() > deadline:
                        remaining.append(left)
                        continue
                    try:
                        items = (await self.material(m["material_id"], info["course_id"], download_dir))["items"]
                    except PortalError as e:
                        if stops(e):
                            remaining.append(left)
                        else:
                            out["errors"].append(f"{m['title']}: {str(e)[:200]}")
                        continue
                    for item in items:
                        out["saved"] += item.get("saved") or []
                        out["links"] += item.get("description_urls") or []
                        if item.get("login_required"):
                            stop["login_required"] = item["download_error"]
                        elif item.get("download_error"):
                            out["errors"].append(f"{item['name']}: {item['download_error'][:200]}")
                        elif not item.get("saved") and item.get("url"):
                            out["links"].append(item["url"])
                    if stop:
                        remaining.append(left)
                for url in lesson["urls"]:
                    if not is_drive_url(url):
                        out["links"].append(url)
                        continue
                    left = {"course": info["course_id"], "url": url, "lesson": lesson["title"]}
                    if stop or loop.time() > deadline:
                        remaining.append(left)
                        continue
                    try:
                        files = await self.save_link(url, info["course_id"], download_dir, lesson["title"])
                    except PortalError as e:
                        if stops(e):
                            remaining.append(left)
                        else:
                            out["errors"].append(f"{url}: {str(e)[:200]}")
                        continue
                    out["saved"] += [f["path"] for f in files["saved"]]
                    out["errors"] += [f"{f['name']}: {f['error']}" for f in files["errors"]]
                out["links"] = list(dict.fromkeys(out["links"]))
        return {**stop, "lessons": lessons, "no_dated_lesson": undated, "remaining": remaining}

    def _remember(self, items: list[dict]) -> None:
        for a in items:
            if a.get("material_id") and a.get("course"):
                self._course_of[a["material_id"]] = a["course"]

    async def _notice_list_page(self, limit: int) -> tuple[Page, str]:
        page = await self._logged_in_page()
        if "homeHoml" not in page.url:
            await self._goto(page, "/lms/homeHoml/")
        html = await self._eval_nav(page, "openInfrInfl('00')", "/lms/infrInfl/", "a[onclick*='clickTitle']")
        size = next((n for n in NOTICE_LIMITS if n >= limit), NOTICE_LIMITS[-1])
        shown = await page.evaluate("document.querySelectorAll(\"a[onclick*='clickTitle']\").length")
        total = parse_notice_list(html)["total"]
        if shown < min(size, total):
            # 画面の「n件表示」を選ぶのと同じ操作(pager.js が #list_form_pager を updateLimit に送り、一覧を描き直す)
            await page.evaluate("""(size) => {
                const sel = document.querySelector('select.limitlist');
                sel.value = String(size);
                sel.dispatchEvent(new Event('change', {bubbles: true}));
                if (window.jQuery) window.jQuery(sel).trigger('change');
            }""", size)
            try:
                await page.wait_for_function(
                    "(n) => document.querySelectorAll(\"a[onclick*='clickTitle']\").length >= n",
                    arg=min(size, total), timeout=15_000)
            except Exception:
                pass
            html = await self.portal._content(page)
        return page, html

    async def notices(self, limit: int = 20) -> dict:
        size = next((n for n in NOTICE_LIMITS if n >= limit), NOTICE_LIMITS[-1])
        # 画面の #list_form_pager と同じ項目。infrInal/index は limit を見ず、利用者が保存した表示件数(初期値 10)で返す。
        # 件数を変えるのは pager.js と同じ infrInal/updateLimit(変えた件数はそのセッションの以後の index にも残る)
        form = {"sortKey": "-6", "page": "1", "limit": str(size), "infType": "00", "readFlg": "1",
                "allTransitionFlg": "", "infId": ""}

        async def op():
            for attempt in range(2):
                _, html = await self._request_pair(("POST", "/lms/infrInfl/", form),
                                                   ("POST", "/lms/infrInal/index", form))
                data = parse_notice_list(html)
                if len(data["items"]) < min(limit, data["total"]):
                    try:
                        html, _ = await self._request("POST", "/lms/infrInal/updateLimit", form, relogin=False)
                    except LoginRequired:
                        raise
                    except PortalError:
                        if attempt == 0 and self._current_sid() is None:
                            continue  # セッション切れ。新しいセッションで infrInfl/ から組み直す
                        raise
                    data = parse_notice_list(html)
                data["items"] = data["items"][:limit]
                return data
            raise PortalError("Ku-LMS のセッションが続けて切れたため、お知らせ一覧を読み取れませんでした。")
        return await self.portal._run(op)

    async def notice_detail(self, notice_id: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9]+", notice_id or ""):
            raise PortalError("notice_id はお知らせ一覧の notice_id(例: INF0000010270502)を指定してください。")

        async def op():
            # 画面の clickTitle と同じく、一覧のフォーム(list_form)に infId を入れて送る。一覧を先に開いて
            # サーバー側の一覧の状態を作ってから送る。読めない形の画面ならブラウザで開く
            form = {"sortKey": "-6", "page": "1", "limit": "10", "infType": "00", "readFlg": "1"}
            try:
                _, html = await self._request_pair(
                    ("POST", "/lms/infrInfl/", form),
                    ("POST", "/lms/infrInfr/index", {**form, "allTransitionFlg": notice_id, "infId": notice_id}),
                )
                detail = parse_notice_detail(html)
            except LoginRequired:
                raise
            except PortalError:
                page, _ = await self._notice_list_page(10)
                html = await self._eval_nav(page, f"clickTitle('{notice_id}')", "/lms/infrInfr/")
                detail = parse_notice_detail(html)
            detail["notice_id"] = notice_id
            return detail
        return await self.portal._run(op)

    # -------------------------------------------------------------- 講義・教材・レポート

    async def _home(self) -> tuple[Page, str]:
        page = await self._logged_in_page()
        if "homeHoml" in page.url:
            try:
                await page.wait_for_selector(".lms-card", state="attached", timeout=10_000)
            except Exception:
                pass
            html = await self.portal._content(page)
            if "lms-card" in html:
                return page, html
        return page, await self._goto(page, "/lms/homeHoml/", ".lms-card")

    async def _fetch_courses(self) -> list[dict]:
        # すでにセッションがあれば直接 HTTP で取る(ブラウザ画面を切り替えずに済む)
        if not self._current_sid():
            page = await self._sso_login()
            if "homeHoml" in page.url:
                try:
                    await page.wait_for_selector(".lms-card", state="attached", timeout=10_000)
                except Exception:
                    pass
                items = parse_courses(await self.portal._content(page))
                if items:
                    self._courses_cache = (items, self.portal._started_at)
                    return items
        html, _ = await self._request("GET", "/lms/homeHoml/doIndex")
        items = parse_courses(html)
        if not items and self._kept is not None:
            self._forget_session()  # 控えたセッションで講義が1つも読めないのはおかしいので、ログインし直して確かめる
            return await self._fetch_courses()
        self._courses_cache = (items, self.portal._started_at)
        return items

    async def _resolve_course(self, course: str) -> dict:
        if self._courses_cache and self._courses_cache[1] == self.portal._started_at:
            try:
                return self.find_course(self._courses_cache[0], course)
            except PortalError:
                pass
        return self.find_course(await self._fetch_courses(), course)

    async def courses(self) -> list[dict]:
        async def op():
            return await self._fetch_courses()
        return await self.portal._run(op)

    @staticmethod
    def find_course(courses: list[dict], course: str) -> dict:
        """講義 ID(KOG…)か講義名(完全一致を優先し、なければ部分一致)から1つの講義を選ぶ。"""
        key = _clean(course)
        usable = _unique_courses(courses)
        hits = [c for c in usable if c["course_id"] == key] or [c for c in usable if c["name"] == key] \
            or [c for c in usable if key.casefold() in c["name"].casefold()]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            raise PortalError(f"「{course}」に当たる講義が Ku-LMS の講義一覧にありません(list_lms_courses で確認してください)。")
        names = "、".join(f"{c['name']}({c['term'] or ''} {c['course_id']})" for c in hits[:10])
        raise PortalError(f"「{course}」に当たる講義が複数あります: {names}。course_id で指定してください。")

    async def _open_course(self, course: str) -> tuple[Page, str, dict]:
        page, home = await self._home()
        courses = parse_courses(home)
        self._courses_cache = (courses, self.portal._started_at)
        info = self.find_course(courses, course)
        html = await self._eval_nav(page, f"formSubmit('{info['course_id']}')", "LinkKougi")
        return page, html, info

    async def course_materials(self, course: str) -> dict:
        async def op():
            info = await self._resolve_course(course)
            data = await self._course_page(info)
            data.update(course_id=info["course_id"], course=info["name"], term=info["term"],
                        slot=f"{info['day']}{info['period'] or ''}", teacher=info["teacher"])
            return data
        return await self.portal._run(op)

    async def _material_http(self, info: dict, material_id: str, pattern: str) -> tuple[str, str] | None:
        """講義の画面と教材の画面を、ブラウザを動かさずに直接 HTTP で取る(画面の kyozaiTitleLink と同じフォームを送る)。
        教材がこの講義にあれば (教材の画面の HTML, 種類)、なければ None。開かない種類なら PortalError。"""
        chtml = self._still_at(info["course_id"])  # 同じ講義の教材を続けて開くときは、講義の画面を開き直さない
        opened = 0
        while opened < 2:
            reused = chtml is not None
            if not reused:
                opened += 1
                chtml = await self._link_course(info["course_id"])
            m = re.search(pattern, chtml)
            if not m:
                if reused:
                    chtml = None  # 控えの後に公開されたのかもしれない。開き直して確かめる
                    continue
                return None
            self._course_html = chtml
            self._course_of[material_id] = info["course_id"]
            kind = m.group(1)
            if kind not in OPENABLE_TYPES:
                raise _not_openable(material_id, kind)
            self._pages.pop(info["course_id"], None)  # 開くと「参照済」などに変わるので、控えの画面は使わない
            chtml = None
            try:
                html, _ = await self._request("POST", MATERIAL_PATH, relogin=False, form={
                    "jyugyoHiddenId": "", "kyozaiId": material_id, "kyozaiSyCdHidden": kind,
                    "teijiKikanGaiHyojiData": "", "pankuzuHantei": "",
                })
            except PortalError:
                if reused or (opened < 2 and self._current_sid() is None):
                    continue  # 途中でセッションが切れた。講義の画面からやり直す
                raise
            marker = MATERIAL_FORMS.get(kind)
            if marker and f'id="{marker}"' not in html:
                if reused:
                    continue
                raise PortalError("Ku-LMS の教材の画面を直接読めませんでした。")
            if kind == "02":
                html = report_page_from_raw(html)
                if html is None:
                    raise PortalError("Ku-LMS のレポートの画面の課題文を直接読めませんでした。")
            return html, kind
        raise PortalError("Ku-LMS のセッションが続けて切れたため、教材を開けませんでした。")

    async def _open_material(self, material_id: str, course: str | None, browser: bool = False,
                             kinds: tuple[str, ...] = OPENABLE_TYPES) -> tuple[Page | None, str, str]:
        """教材を開く。course があれば講義の画面から、なければ課題一覧(未済のレポートなど)から開く。
        講義が分かれば、まずブラウザを動かさずに直接 HTTP で開く(このとき返す Page は None)。
        browser=True(レポートの提出・テスト)か、直接開けない画面なら、ブラウザで画面をたどって開く。
        kinds 以外の種類の教材は開かない。"""
        if not re.fullmatch(r"[A-Z]{3}\d{10,}", material_id or ""):
            raise PortalError("material_id は list_lms_materials / list_lms_assignments の material_id(例: SRY0000002550556)を指定してください。")
        self._course_html = None
        pattern = rf"kyozaiTitleLink\(\s*'{material_id}'\s*,\s*'(\d+)'"
        m = None
        known = course or self._course_of.get(material_id)
        if known and not browser:
            try:
                info = await self._resolve_course(known)
            except PortalError:
                if course:
                    raise
                info = None  # 覚えていた講義名で決まらなければ(同じ名前の講義が複数あるなど)、課題一覧から開く
            if info is not None:
                try:
                    found = await self._material_http(info, material_id, pattern)
                except (LoginRequired, _NotOpenable):
                    raise
                except PortalError:
                    found = False  # 直接は読めなかった。下でブラウザで開く
                if found:
                    return None, found[0], found[1]
                if found is None:
                    if course:
                        raise PortalError(f"{material_id} はこの講義の教材にないか、公開が終わっていて開けません。")
                    known = None  # 覚えていた講義にはなかった。課題一覧から開く
                self._course_html = None
        self._pages.clear()  # ここからはブラウザで開く。教材の状況が変わるので、控えの画面は使わない
        if known:
            try:
                page, src, info = await self._open_course(known)
                self._course_html = src
                m = re.search(pattern, src)
                if m:
                    self._course_of[material_id] = info["course_id"]
            except LoginRequired:
                raise
            except PortalError:
                if course:
                    raise
                # 覚えていた講義名で開けなかったら(同じ名前の講義が複数あるなど)、課題一覧から開く
        if m is None and not course:
            page = await self._logged_in_page()
            src = await self._goto(page, "/lms/klmsKlil/", "table.lms-loga-table tr td")
            self._remember(parse_assignments(src))
            m = re.search(pattern, src)
        if not m:
            where = "この講義の教材" if course else "課題一覧(未済のレポート・テストなど)"
            hint = "" if course else "資料や提出済みのレポートは course(講義名か講義 ID)も指定してください。"
            raise PortalError(f"{material_id} は{where}にないか、公開が終わっていて開けません。{hint}")
        kind = m.group(1)
        if kind not in kinds:
            if kind in OPENABLE_TYPES:
                raise _NotOpenable(f"{material_id} は{MATERIAL_TYPES[kind]}です。{MATERIAL_TYPES[kinds[0]]}の material_id を指定してください。")
            raise _not_openable(material_id, kind)
        html = await self._eval_nav(page, f"kyozaiTitleLink('{material_id}','{kind}')", "yozaiTitle")
        return page, html, kind

    async def _download(self, html: str, item: dict, dest_dir: Path, sid: str | None) -> Path:
        """Ku-LMS に置かれた資料ファイルを、資料の画面のフォーム(srcl_form)と同じ内容で取り出して保存する。"""
        fields = form_fields(html, "srcl_form")
        fields["fileId"] = item["file_id"]
        if item.get("syosai_id"):
            fields["syosaiId"] = item["syosai_id"]
        if item["type"] == "file":
            action = "downloadFile"
        else:
            action = "downloadOffice" if item.get("office") else "downloadImage"
        if not sid:
            raise PortalError("Ku-LMS のセッションが切れたため、ファイルを取り出せませんでした。もう一度開いてください。")
        http = await self._sender(sid)
        resp = await http.post(f"{BASE}/lms/srcsSrcl/{action};SID={sid}", form=fields, timeout=NAV_TIMEOUT_MS * 4)
        ctype = resp.headers.get("content-type", "")
        if not resp.ok or ctype.startswith("text/html"):
            raise PortalError(f"「{item['name']}」をダウンロードできませんでした(HTTP {resp.status}, {ctype or '種類不明'})。")
        name = download_name(resp.headers.get("content-disposition", ""), item["name"])
        path, _ = save_bytes(dest_dir, name, await resp.body())
        return path

    async def material(self, material_id: str, course: str | None = None, download_dir: Path | None = None) -> dict:
        """教材を開く。資料のファイルは download_dir/<講義名>/<番号 授業(回)>/ に保存する。資料に複数のファイルがあるときは
        さらに資料名のフォルダを作る(download_dir が None なら保存しない)。"""
        async def op():
            page, html, kind = await self._open_material(material_id, course)
            if kind == "02":
                data = parse_report(html)
            else:
                data = parse_material(html)
                if download_dir is not None:
                    dest = download_dir / safe_name(data["course"], "その他")
                    lesson = (lesson_folder(self._course_html, material_id=material_id) if self._course_html else None) \
                        or (safe_name(data["lesson"]) if data.get("lesson") else None)
                    if lesson:
                        dest = dest / lesson
                    if len(data["items"]) > 1:
                        dest = dest / safe_name(data["title"], material_id)
                    # 直接 HTTP で開いたときはブラウザの画面がないので、今のセッション ID でファイルを取り出す
                    sid = self._sid(page) if page is not None else self._current_sid()
                    drive: Drive | None = None  # Google ドライブのリンクがあるときだけ、ブラウザを用意する
                    login: LoginRequired | None = None
                    for item in data["items"]:
                        try:
                            if login and item.get("type") == "link" and is_drive_url(item.get("url")):
                                raise login  # 同じ理由で失敗するので、待たずに済ませる
                            if item.get("type") in ("file", "reference"):
                                item["saved"] = [str(await self._download(html, item, dest, sid))]
                            elif item.get("type") == "link" and is_drive_url(item.get("url")):
                                if drive is None:
                                    drive = Drive(page or await self.portal._start())
                                files = await drive.save(item["url"], dest, item["name"])
                                item["saved"] = [f["path"] for f in files if "path" in f]
                                if errs := [f"{f['name']}: {f['error']}" for f in files if "error" in f]:
                                    item["download_error"] = " / ".join(errs)
                        except PortalError as e:  # LoginRequired も含む
                            item["download_error"] = str(e)
                            if isinstance(e, LoginRequired):
                                item["login_required"], login = True, e
                    if login:
                        await self.portal.close()  # 手動ログイン(capture.py)が同じプロファイルで Edge を開けるように
            return {"material_id": material_id, "kind": MATERIAL_TYPES[kind], **data}
        return await self.portal._run(op)

    async def save_link(self, url: str, course: str | None, download_dir: Path, lesson: str | None = None) -> dict:
        """授業の説明文や課題文にある Google ドライブ・ドキュメントのリンクの中身を download_dir/<講義名>/<番号 授業(回)>/ に
        保存する(lesson を省略したときは講義名のフォルダの直下)。"""
        if not is_drive_url(url):
            raise PortalError("Google ドライブ・Google ドキュメントのリンクだけ保存できます。")

        async def op():
            name, sub = course or "その他", None
            if course and lesson:
                info = await self._resolve_course(course)
                chtml = self._still_at(info["course_id"]) or await self._link_course(info["course_id"])
                name = info["name"]
                sub = lesson_folder(chtml, lesson=lesson)
                if sub is None:
                    raise PortalError(f"「{lesson}」という授業が {name} にありません(list_lms_materials の title を指定してください)。")
            elif course and re.fullmatch(r"KOG\d+", course.strip()):
                name = (await self._resolve_course(course))["name"]
            dest = download_dir / safe_name(name, "その他")
            if sub:
                dest = dest / sub
            page = await self.portal._start()
            files = await Drive(page).save(url, dest, "")
            return {"url": url, "course": name, "saved": [f for f in files if "path" in f],
                    "errors": [f for f in files if "error" in f]}
        return await self.portal._run(op)

    async def submit_report(self, material_id: str, course: str | None, files: list[Path], answer: str | None,
                            comment: str | None, commit: bool, keep_existing_files: bool = False,
                            expected_files: list[str] | None = None, expected_state: dict | None = None) -> dict:
        """レポートを提出する。commit=False なら提出画面を読んで内容を確かめるだけ(何も送らない)。
        commit=True なら、送るファイル(expected_files)と Ku-LMS に出ている内容(expected_state。確認時の _pinned)が
        確認時のままなのを確かめてから送る。送る前に失敗したときは NotSent を出す。
        ファイルを付けて出し直すときは、前に出したファイルを画面の[クリア]と同じ方法で消してから送る
        (Ku-LMS は前のファイルを残したまま新しいファイルを足すため)。keep_existing_files=True なら残す。"""
        progress = {"sent": False}

        async def op():
            # 確かめるだけなら直接 HTTP で読む。実際に送るときは、これまでどおりブラウザで画面をたどる
            page, html, kind = await self._open_material(material_id, course, browser=commit)
            if kind != "02":
                raise PortalError(f"{material_id} はレポートではありません。")
            info = parse_report(html)
            if not info["can_submit"]:
                raise PortalError("このレポートの画面に[提出]ボタンがありません(提出できない状態です)。")
            modes = info["answer_modes"]
            if files and "file" not in modes:
                raise PortalError("このレポートはファイルを付けて提出する形式ではありません(回答欄に書く形式です)。answer を使ってください。")
            if answer is not None and "text" not in modes:
                raise PortalError("このレポートには回答欄がありません(ファイルを付けて提出する形式です)。file_paths を使ってください。")
            if not files and answer is None:
                need = "file_paths(提出するファイル)" if modes == ["file"] else "answer(回答)"
                raise PortalError(f"提出する内容がありません。{need}を指定してください。")
            existing = list(zip(info["existing_files"], info["existing_file_ids"]))
            replace = bool(files) and not keep_existing_files and bool(existing)
            if replace and not all(fid for _, fid in existing):
                raise PortalError("前に出したファイルの ID が画面から読めなかったので、置き換えられません(画面が変わった可能性があります)。")
            kept = 0 if replace or not files else len(existing)
            if len(files) + kept > info["max_files"]:
                raise PortalError(f"ファイルは前に出したものと合わせて {info['max_files']} 個までです"
                                  f"(前のファイル {kept} 個 + 新しいファイル {len(files)} 個)。")
            if sum(f.stat().st_size for f in files) > REPORT_TOTAL_MAX:
                raise PortalError("ファイルの合計が 100MB を超えています。")
            deadline = datetime.fromisoformat(info["deadline"]) if info["deadline"] else None
            preview = {
                "material_id": material_id,
                "title": info["title"], "course": info["course"], "lesson": info["lesson"],
                "period": info["period"], "status": info["status"], "correction": info["correction"],
                "files": [{"name": f.name, "path": str(f), "bytes": f.stat().st_size} for f in files],
                "answer": answer, "comment": comment,
                "current_answer": info["current_answer"], "current_comment": info["current_comment"],
                "existing_files": info["existing_files"],
                "removed_files": [name for name, _ in existing] if replace else [],
            }
            warnings = []
            if replace:
                warnings.append(f"前に出したファイル {len(existing)} 個を消して、新しいファイルに置き換えます。")
            elif files and existing:
                warnings.append(f"前に出したファイル {len(existing)} 個は残したまま、新しいファイルを足します。")
            if deadline and deadline < now_jst():
                warnings.append("提出期間の終わりを過ぎています(画面に[提出]ボタンはあります)。")
            if info["status"] not in (None, "未提出", "未参照", "一時保存"):
                warnings.append(f"状況は「{info['status']}」です。提出すると前の提出内容を訂正(上書き)します(提出後の訂正: {info['correction']})。")
            if warnings:
                preview["warnings"] = warnings
            before = report_state(info)
            if not commit:
                return {**preview, "_pinned": before}
            if expected_state is None:
                raise PortalError("確認時の提出状況の情報がありません。")
            if before != expected_state:
                labels = {"files": "ファイル", "answer": "回答", "comment": "コメント", "period": "提出期間",
                          "deadline": "提出期限", "correction": "提出後の訂正可否", "status": "提出状況"}
                changed = [label for name, label in labels.items() if before[name] != expected_state.get(name)]
                raise PortalError(f"確認した後で、Ku-LMS に出ている{'・'.join(changed) or '提出内容'}が変わりました。")
            if expected_files is None or len(expected_files) != len(files):
                raise PortalError("確認時のファイル情報がありません。")
            uploads = []
            for f, expected in zip(files, expected_files):
                with f.open("rb") as stream:
                    data = stream.read(REPORT_FILE_MAX + 1)
                if fingerprint_bytes(data) != expected:
                    raise PortalError(f"確認後に {f.name} の中身が変わったため、提出を中止しました。")
                uploads.append({
                    "name": f.name,
                    "mimeType": mimetypes.guess_type(f.name)[0] or "application/octet-stream",
                    "buffer": data,
                })
            if answer is not None:
                await page.fill("textarea[name='answer']", answer)
            if comment is not None:
                await page.fill("textarea[name='note']", comment)
            if replace:
                for _, fid in existing:
                    await page.evaluate("(id) => delFile(id)", fid)  # 画面の[クリア]と同じ(delFileId を足す)
            for i, upload in enumerate(uploads):
                await page.set_input_files(f"input[name='makeFile[{i}]']", upload)
            # [提出]ボタン(repoSubmit)は確認ダイアログのあとフォームを送るだけなので、同じフォームを直接送る
            progress["sent"] = True  # ここから先の失敗は、送れているかもしれない
            async with page.expect_navigation(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS * 4):
                await page.evaluate("""() => {
                    const f = document.getElementById('rptc_form');
                    f.action = f.action.replace(/\\/lms\\/rptsRptc\\/[^;]*/, '/lms/rptsRptc/entryReport');
                    f.submit();
                }""")
            await self.portal._settle(page)
            after = await self.portal._content(page)
            soup = _soup(after)
            errors = [_text(e) for e in soup.select(".messageArea, .lms-error, .error, .errorMessage") if _text(e)]
            result = dict(
                preview,
                submitted=None,
                submission_result="sent_unverified",
                page=page.url.split(";")[0],
                message=" / ".join(dict.fromkeys(errors)) or None,
                next_step=(
                    "提出操作は行いましたが、受付の成否は未確認です。"
                    "自動で再送せず、Ku-LMSで提出内容を確認してください。"
                ),
            )
            # 提出後の画面を講義から開き直して、送った内容が出ているかを確かめる
            where = course or self._course_of.get(material_id) or info["course"]
            result["status_after"] = None
            try:
                for wait in (0, VERIFY_WAIT_S):  # 反映が遅れているだけかもしれないので、変わっていなければもう1回だけ見る
                    await asyncio.sleep(wait)
                    _, again, _ = await self._open_material(material_id, where)
                    now = parse_report(again)
                    submitted, reason = judge_submission(before, now, [f.name for f in files], replace, answer, comment)
                    if submitted is not False:
                        break
            except Exception as e:  # 期限が過ぎて開けなくなった場合など
                result["status_check"] = f"提出後の状況を確かめられませんでした: {str(e)[:120]}"
                return result
            result.update(status_after=now["status"], files_after=now["existing_files"], status_check=reason)
            if submitted:
                result.update(submitted=True, submission_result="confirmed")
                del result["next_step"]
            elif submitted is False:
                result.update(submitted=False, submission_result="not_accepted", next_step=(
                    "提出は受け付けられていないようです。message があれば利用者に伝え、自動で再送せずに、"
                    "出し直すかどうかを利用者に確かめてから、confirm_token なしで確認からやり直してください。"))
            return result
        if not commit:
            return await self.portal._run(op)
        try:
            return await self.portal._run_once(op)
        except PortalError as e:
            if progress["sent"]:
                raise
            raise NotSent(f"{e}\nまだ提出していません。confirm_token なしで呼び直して、確認からやり直してください。") from e
        finally:
            # 送ったら(失敗しても)課題の状況が変わり得るので、控えを捨てる
            self._assignments_cache = self._at_course = None
            self._pages.clear()

