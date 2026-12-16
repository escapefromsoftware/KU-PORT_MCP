"""前回の確認から変わったこと(Ku-LMS の教材・期限、成績、時間割の教室、休講などの掲示)を調べる。

- 確認したときの状態を downloads/changes_state.json に保存し、次の確認で比べる。成績も含むので git 管理外のフォルダに置く。
- 利用者自身の操作で変わるもの(未参照 → 参照済、未提出 → 提出済)や、期限が過ぎて「公開終了」になっただけのものは変更に数えない。
- 見つけた変更は履歴としても残す(応答が途中で切れても、後から取り出せるように)。
- 複数のクライアントから同時に使われるので、ポータルを読み終えてから、ロックの中で「読み込み → 比較 → 保存」をまとめて行う。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .portal import ROOT, PortalError

STATE_PATH = ROOT / "downloads" / "changes_state.json"
VERSION = 1
HISTORY_DAYS = 60
HISTORY_MAX = 1000
CLOSED = "公開終了"
# 利用者が開いた・出したことで変わる状態
OWN_STATUSES = ("参照済", "一部参照", "提出済", "実施済", "回答済", "実施中")
DONE_STATUSES = ("提出済", "実施済", "回答済", "評価済")
MANY_REMOVED = 5  # 1つの講義でこれより多く消えたら、1件にまとめる
NOTICES_MAX = 1000  # 一度見た掲示を覚えておく件数
LOCK_STALE_S = 30  # ロックがこれより古ければ、途中で落ちたとみなして外す

# ------------------------------------------------------------------ 状態の作成


def lms_state(pages: list[tuple[dict, dict]]) -> dict:
    """[(講義, 講義の画面)] → {講義 ID: {"name", "items": {キー: 項目}}}。"""
    state = {}
    for info, page in pages:
        items: dict[str, dict] = {}

        def put(key: str, value: dict) -> None:
            n, unique = 2, key
            while unique in items:  # 同じ名前の授業が並ぶことがある
                unique, n = f"{key}#{n}", n + 1
            items[unique] = value

        for lesson in page["lessons"]:
            # 見た目の文字が同じままリンク先だけ変わることもあるので、URL も含める
            text = "\n".join([lesson.get("description") or "", *(lesson.get("urls") or [])]).strip()
            put(f"授業:{lesson['title']}", {
                "kind": "授業", "title": lesson["title"], "date": lesson.get("date"),
                "text": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16] if text else None,
            })
            for m in lesson["materials"]:
                put(m.get("material_id") or f"{m.get('kind')}:{lesson['title']}:{m.get('title')}", {
                    "kind": m.get("kind"), "title": m.get("title"), "lesson": lesson["title"],
                    "until": m.get("until"), "status": m.get("status"), "material_id": m.get("material_id"),
                })
        state[info["course_id"]] = {"name": info["name"], "items": items}
    return state


def grades_state(data: dict) -> dict:
    courses = {}
    for c in data.get("courses") or []:
        key = "|".join(str(c.get(k) or "") for k in ("year", "term", "name", "teacher"))
        while key in courses:
            key += "#"
        courses[key] = {k: c.get(k) for k in ("year", "term", "name", "credits", "grade", "in_progress")}
    return {"courses": courses, "gpa_total": data.get("gpa_total"),
            "gpa_by_term": {g.get("term"): g.get("gpa") for g in data.get("gpa_by_term") or []}}


def timetable_state(data: dict) -> dict:
    slots = {}
    for c in data.get("classes") or []:
        slots[f"{c.get('day')}{c.get('period')}|{c.get('code')}"] = {
            "slot": f"{c.get('day')}{c.get('period')}", "name": c.get("name"), "room": c.get("room"), "campus": c.get("campus")}
    return {"term": data.get("term"), "slots": slots}


def notices_state(data: dict) -> dict:
    """時間割変更の掲示。既読/未読は利用者の操作で、並び順(nth)はほかの掲示の増減で変わるので比べない。"""
    if "時間割変更" not in (data.get("tab") or ""):
        raise PortalError("掲示の「時間割変更」タブを読み取れませんでした。")
    items, seen = {}, Counter()
    for section in data.get("sections") or []:
        for it in section.get("items") or []:
            value = {k: it.get(k) for k in ("title", "sender", "date")}
            key = "|".join(str(v or "") for v in value.values())
            seen[key] += 1  # 件名も日付も同じ掲示が複数あれば、件数で区別する
            items[f"{key}#{seen[key]}"] = value
    return {"items": items}


# ------------------------------------------------------------------ 比較


def _entry(change: str, item: dict, **extra) -> dict:
    keep = {k: item[k] for k in ("kind", "title", "lesson", "until", "date", "material_id") if item.get(k)}
    return {"change": change, **keep, **extra}


def diff_lms(old: dict, new: dict) -> list[dict]:
    """両方にある講義だけを項目ごとに比べる(クォーターが変わって開かなくなった講義は、消えたとみなさない)。"""
    changes = []
    for cid, course in new.items():
        before = old.get(cid)
        if before is None:
            changes.append({"course": course["name"], "course_id": cid, "change": "新しい講義", "items": len(course["items"])})
            continue
        found = []
        for key, item in course["items"].items():
            prev = before["items"].get(key)
            if prev is None:
                found.append(_entry("追加", item))
                continue
            if item["title"] != prev["title"]:
                found.append(_entry("名前の変更", item, before=prev["title"]))
            if item["kind"] == "授業":
                if item["date"] != prev["date"]:
                    found.append(_entry("授業日の変更", item, before=prev["date"], after=item["date"]))
                if item["text"] != prev["text"]:
                    found.append(_entry("説明文の変更", item))
                continue
            if item["until"] != prev["until"] and item["until"] != CLOSED:
                found.append(_entry("期限の変更", item, before=prev["until"], after=item["until"]))
            was, now = prev["status"] or "", item["status"] or ""
            if was == "参照済" and now in ("未参照", "一部参照"):
                found.append(_entry("資料の更新", item))  # 開いた後でファイルが足された・差し替えられた
            elif was != now and now not in OWN_STATUSES and (not now.startswith("未") or was in DONE_STATUSES):
                found.append(_entry("状態の変更", item, before=was, after=now))
        removed = [v for k, v in before["items"].items() if k not in course["items"]]
        if len(removed) > MANY_REMOVED:
            found.append({"change": "削除", "title": f"{len(removed)}件の授業・教材が見えなくなった"})
        else:
            found += [_entry("削除", v) for v in removed]
        changes += [{"course": course["name"], "course_id": cid, **f} for f in found]
    return changes


def diff_grades(old: dict, new: dict) -> list[dict]:
    changes = []
    for key, c in new["courses"].items():
        prev = old["courses"].get(key)
        head = {"name": c["name"], "year": c["year"], "term": c["term"]}
        if prev is None:
            changes.append({"change": "科目の追加", **head, "grade": c["grade"]})
        elif c["grade"] != prev["grade"]:
            changes.append({"change": "成績の発表" if prev["grade"] is None else "成績の変更", **head,
                            "before": prev["grade"], "after": c["grade"]})
    changes += [{"change": "科目の削除", "name": c["name"], "year": c["year"], "term": c["term"]}
                for key, c in old["courses"].items() if key not in new["courses"]]
    if new["gpa_total"] != old["gpa_total"]:
        changes.append({"change": "通算GPA", "before": old["gpa_total"], "after": new["gpa_total"]})
    for term, gpa in new["gpa_by_term"].items():
        if gpa != old["gpa_by_term"].get(term):
            changes.append({"change": "学期GPA", "term": term, "before": old["gpa_by_term"].get(term), "after": gpa})
    return changes


def _place(slot: dict) -> str:
    return " ".join(x for x in (slot["room"], slot["campus"]) if x)


def diff_timetable(old: dict, new: dict) -> list[dict]:
    if old["term"] != new["term"]:
        return [{"change": "時間割の学期が変わった", "before": old["term"], "after": new["term"]}]
    changes = []
    for key, c in new["slots"].items():
        prev = old["slots"].get(key)
        if prev is None:
            changes.append({"change": "授業の追加", **c})
        elif (c["room"], c["campus"]) != (prev["room"], prev["campus"]):
            changes.append({"change": "教室の変更", "slot": c["slot"], "name": c["name"],
                            "before": _place(prev), "after": _place(c)})
    return changes + [{"change": "授業の削除", **c} for key, c in old["slots"].items() if key not in new["slots"]]


def diff_notices(old: dict, new: dict) -> list[dict]:
    """新しい掲示だけ(掲示期間が終わって消えたものは知らせない)。"""
    return [{"change": "新しい掲示", **v} for k, v in new["items"].items() if k not in old["items"]]


DIFFS = {"lms": diff_lms, "grades": diff_grades, "timetable": diff_timetable, "class_changes": diff_notices}


def looks_broken(area: str, old: dict | None, new: dict) -> bool:
    """中身が空か、前の半分より少ない = 画面を一部しか読めていない可能性が高い。比べず、前の状態を残す。"""
    if area == "class_changes":
        return False  # 掲示がないのは普通。タブを読めなかったときは notices_state がエラーにする
    if area == "lms":
        return not new
    part = {"grades": "courses", "timetable": "slots"}[area]
    if area == "timetable" and old and old["term"] != new["term"]:
        old = None
    return not new[part] or bool(old) and len(new[part]) * 2 < len(old[part])


# ------------------------------------------------------------------ 保存


def load() -> dict:
    """{"version", "areas": {名前: {"at", "data"}}, "history": [{"at", "area", ...}]}。"""
    empty = {"version": VERSION, "areas": {}, "history": []}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty
    except (OSError, ValueError) as e:
        raise PortalError(f"前回の状態({STATE_PATH})を読めませんでした。消すと、次の確認が最初の記録になります。詳細: {e}") from e
    if not isinstance(data, dict) or data.get("version") != VERSION:
        return empty
    return data


@contextmanager
def locked():
    """状態ファイルの読み込みから保存までを、ほかのプロセスと重ならないようにする(中で時間のかかる処理をしないこと)。"""
    path = Path(f"{STATE_PATH}.lock")
    deadline = time.monotonic() + 5
    while True:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except OSError as e:  # Windows では、消している途中のファイルが PermissionError になる
            try:
                if time.time() - path.stat().st_mtime > LOCK_STALE_S:
                    path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise PortalError(f"前回の状態をほかのクライアントが使用中か、書き込めません。少し待ってやり直してください: {e}") from e
            time.sleep(0.05)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def save(state: dict) -> None:
    tmp = Path(f"{STATE_PATH}.{os.getpid()}.tmp")
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise PortalError(f"確認した状態を保存できませんでした(次回も同じ変更が出ます): {e}") from e


def compare(state: dict, area: str, new: dict, now: datetime) -> list[dict] | None:
    """state の前回の記録と比べ、state を新しい記録に更新する。初めて記録するときは None。"""
    entry = state["areas"].get(area)
    year = now.year - (now.month < 4)
    if area == "lms" and entry and entry.get("year") != year:
        entry = None  # 年度が変わると講義が入れ替わる。前の年度の記録は捨てて、記録し直す
    old = entry["data"] if entry else None
    if looks_broken(area, old, new):
        raise PortalError("画面を読み取れなかったか、前回より大幅に少ないため、比べませんでした(前回の記録はそのまま)。"
                          f"画面の内容が正しいのにこれが続くときは、{STATE_PATH} を消すと記録し直せます。")
    data = new
    if area == "lms" and old:
        # 中身がすべて消えた講義は、読めなかっただけの可能性が高いので比べない。
        # 今回開かなかった講義の記録も残し、次に開いたときに比べられるようにする
        new = {cid: c for cid, c in new.items() if c["items"] or not (cid in old and old[cid]["items"])}
        data = {**old, **new}
    elif area == "class_changes" and old:
        # 一度見た掲示を覚えておく(一時的に読めなかった・表示から外れた掲示を、また新しいと知らせないため)
        merged = {**old["items"], **new["items"]}
        data = {"items": dict(list(merged.items())[-NOTICES_MAX:])}
    found = None if old is None else DIFFS[area](old, new)
    at = now.isoformat(timespec="minutes")
    state["areas"][area] = {"at": at, "year": year, "data": data}
    state["history"] += [{"at": at, "area": area, **c} for c in found or []]
    return found


def trim_history(state: dict, now: datetime) -> None:
    limit = (now - timedelta(days=HISTORY_DAYS)).isoformat(timespec="minutes")
    state["history"] = [h for h in state["history"] if h["at"] >= limit][-HISTORY_MAX:]
