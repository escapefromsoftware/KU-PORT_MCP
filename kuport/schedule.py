"""授業日程表(大学の公開サイトの PDF)から実際の授業日を読み、時間割をカレンダー(.ics)にする。

- 授業日程表は、授業がある日をマスの色で示している(文字だけでは休日や冬休みが分からない)。色の意味は表の下の凡例から読む。
  前期/後期の色は 1Q/3Q の凡例(「1Q前期授業期間」「3Q後期授業期間」)と共通で、2Q・4Q の期間は2色が並ぶ。
- 振替の日は、マスに曜日の文字がある(例: 1/13(水) に「月」= 月曜の授業を行う)。
- 読み取った結果は、授業開始日(handbook.parse_quarter_dates)や授業の回数と合うかを確かめ、合わなければ使わない。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from time import monotonic

from . import handbook
from .portal import PortalError

WEEKDAYS = "月火水木金土日"
QUARTERS = (1, 2, 3, 4)
SEMESTER = {1: "前期", 2: "前期", 3: "後期", 4: "後期"}
# 授業日程表の「授業時間」。1限目から順に (開始, 終了)
PERIODS = {1: ("08:30", "10:00"), 2: ("10:10", "11:40"), 3: ("12:30", "14:00"),
           4: ("14:10", "15:40"), 5: ("15:50", "17:20"), 6: ("17:30", "19:00")}
# 2・3限の連続授業では、3限が昼休みの前になる
CONSECUTIVE_THIRD = ("11:50", "13:20")
# 凡例の文字 → 授業の種類
LEGEND = {"1Q前期授業期間": "前期", "2Q授業期間": "2Q", "3Q後期授業期間": "後期", "4Q授業期間": "4Q"}
CACHE_VERSION = 1

# ------------------------------------------------------------------ 授業日程表の PDF


def _apply(point: tuple[float, float], m) -> tuple[float, float]:
    x, y = point
    return x * m[0] + y * m[2] + m[4], x * m[1] + y * m[3] + m[5]


def read_page(pdf: Path) -> tuple[list[tuple], list[tuple]]:
    """PDF の1ページ目の (塗りつぶした長方形 [(色, x0, y0, x1, y1)], 文字 [(文字, x, y)])。"""
    from pypdf import PdfReader

    rects: list[tuple] = []
    texts: list[tuple] = []
    path: list[tuple] = []
    fill: list = [None]
    saved: list = []

    def on_operator(op, args, cm, _tm) -> None:
        name = op.decode("latin-1") if isinstance(op, bytes) else op
        if name in ("rg", "g", "k"):
            fill[0] = (name, *(round(float(a), 2) for a in args))
        elif name in ("sc", "scn", "cs"):
            fill[0] = None  # 色空間を指定した塗り(この表では使われていない)は色が分からない
        elif name == "q":
            saved.append(fill[0])
        elif name == "Q" and saved:
            fill[0] = saved.pop()
        elif name == "re":
            x, y, w, h = (float(a) for a in args)
            (ax, ay), (bx, by) = _apply((x, y), cm), _apply((x + w, y + h), cm)
            path.append((min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)))
        elif name in ("f", "F", "f*", "B", "B*", "b", "b*"):
            rects.extend((fill[0], *r) for r in path)
            path.clear()
        elif name in ("n", "S", "s"):
            path.clear()

    def on_text(text, cm, tm, _font, _size) -> None:
        if text.strip():
            texts.append((unicodedata.normalize("NFKC", text.strip()), *_apply((tm[4], tm[5]), cm)))

    PdfReader(str(pdf)).pages[0].extract_text(visitor_operand_before=on_operator, visitor_text=on_text)
    return rects, texts


def _color_at(rects: list[tuple], x: float, y: float):
    """点 (x, y) を塗っている色(重なっていれば後から塗ったもの)。"""
    return next((r[0] for r in reversed(rects) if r[1] <= x <= r[3] and r[2] <= y <= r[4]), None)


def read_class_days(rects: list[tuple], texts: list[tuple], year: int) -> dict[date, dict] | None:
    """授業日 → {"kinds": ["前期", "2Q"], "as_weekday": "月"(振替の日だけ)}。表の作りが違って読めなければ None。"""
    # 凡例: 文字の右隣のマスの色
    colors: dict = {}
    for text, x, y in texts:
        kind = LEGEND.get(re.sub(r"\s+", "", text))
        if kind is None:
            continue
        # 右側で最も近い、色の付いた長方形
        right = [r for r in rects if r[0] not in (None, ("g", 1.0), ("g", 0.0)) and r[1] > x and r[2] <= y + 4 <= r[4]
                 and r[3] - r[1] > 10]
        if not right:
            return None
        colors[min(right, key=lambda r: r[1])[0]] = kind
    if sorted(colors.values()) != sorted(LEGEND.values()):
        return None

    # 曜日の見出し(日〜土)が左右に2組ある。左が4〜9月、右が10〜3月
    heads = [t for t in texts if t[0] in "日月火水木金土" and len(t[0]) == 1]
    rows = Counter(round(t[2]) for t in heads)
    head_y = next((y for y, n in rows.most_common() if n >= 14), None)
    if head_y is None:
        return None
    line = sorted((t for t in heads if round(t[2]) == head_y), key=lambda t: t[1])
    if "".join(t[0] for t in line) != "日月火水木金土" * 2:
        return None

    result: dict[date, dict] = {}
    for half, months in ((line[:7], range(4, 10)), (line[7:], (10, 11, 12, 13, 14, 15))):
        pitch = (half[6][1] - half[1][1]) / 5
        # マスの左端は日付の数字のすぐ左。見出しの文字(幅約10)はマスの中央にある
        lefts = [h[1] + 5 - pitch / 2 for h in half]
        cells = []  # (行の y, 列, 日)
        for text, x, y in texts:
            m = re.match(r"(\d{1,2})(?!\d|[:~～-])", text)
            if not m or y >= head_y or not lefts[0] - 2 <= x < lefts[6] + pitch:
                continue
            column = max(i for i in range(7) if x >= lefts[i] - 4) if x >= lefts[0] - 4 else 0
            cells.append((y, column, int(m[1])))
        # 上の行から順に読み、日付が1に戻ったら次の月
        cells.sort(key=lambda c: (-round(c[0]), c[1]))
        index, previous = -1, 99
        for y, column, number in cells:
            if number == 1:
                index += 1
            elif number != previous + 1:
                if index + 1 >= len(months):
                    break  # 表の下の「授業時間」など
                return None
            if index >= len(months):
                break
            previous = number
            month = months[index]
            try:
                day = date(year + (month > 12), (month - 1) % 12 + 1, number)
            except ValueError:
                return None
            if (day.weekday() + 1) % 7 != column:
                return None  # 曜日の列と日付が合わない
            left = lefts[column]
            # 色はマスの右半分に付く。2色のときは左右に並ぶので、細かく見て集める
            found = {_color_at(rects, left + pitch * f, y + 3) for f in (0.5, 0.6, 0.7, 0.8, 0.9)}
            kinds = {colors[c] for c in found if c in colors}
            mark = next((t[0] for t in texts if t[0] in WEEKDAYS[:6] and len(t[0]) == 1 and abs(t[2] - y) < 4
                         and left + pitch * 0.3 < t[1] < left + pitch), None)
            if kinds or mark:
                result[day] = {"kinds": sorted(kinds)}
                if mark:
                    result[day]["as_weekday"] = mark
    # 振替の日は専用の色なので、前後の授業日と同じ種類とみなす
    plain = sorted(d for d, v in result.items() if v["kinds"])
    for day, value in result.items():
        if not value["kinds"]:
            before = [d for d in plain if d < day]
            if not before:
                return None
            value["kinds"] = result[before[-1]]["kinds"]
    return result


def held(value: dict, quarter: int, whole_semester: bool) -> bool:
    """その日に、quarter の授業(whole_semester なら前期/後期を通した授業)があるか。"""
    semester = SEMESTER[quarter] in value["kinds"]
    if whole_semester or quarter in (1, 3):
        return semester
    return f"{quarter}Q" in value["kinds"]


def weekday_of(day: date, value: dict) -> str:
    return value.get("as_weekday") or WEEKDAYS[day.weekday()]


def quarter_of(day: date, quarters: dict[int, dict[str, str]]) -> int:
    """day のクォーター(授業開始日で区切る。1Q の開始前は 1)。"""
    return max((q for q in QUARTERS if date.fromisoformat(quarters[q]["start"]) <= day), default=1)


def current_quarter(day: date, days: dict[date, dict], quarters: dict[int, dict[str, str]]) -> int:
    """day か、その後の最初の授業日のクォーター(クォーターの間の休みは次のクォーター)。"""
    return quarter_of(min((d for d in days if d >= day), default=day), quarters)


def check_class_days(days: dict[date, dict] | None, quarters: dict[int, dict[str, str]]) -> bool:
    """読み取りが正しそうか: 各クォーターの最初の授業日が授業開始日と同じで、月〜土のどの曜日もちょうど7回ある
    (全8回のうち1回は遠隔。2025・2026年度の全クォーターで確認)。前期/後期を通した授業の日も同じように確かめる。"""
    if not days:
        return False
    for q in QUARTERS:
        for whole_semester in (False, True):
            inside = [d for d in days if quarter_of(d, quarters) == q and held(days[d], q, whole_semester)]
            if not inside or min(inside).isoformat() != quarters[q]["start"]:
                return False
            if Counter(weekday_of(d, days[d]) for d in inside) != dict.fromkeys(WEEKDAYS[:6], 7):
                return False
    return True


# (CACHE_DIR, year) → (いつまで使うか(monotonic), 授業日 or None)
_MEMORY: dict[tuple[Path, int], tuple[float, dict[date, dict] | None]] = {}


async def class_days(year: int) -> dict[date, dict] | None:
    """year 年度の授業日(読めないときは None)。読めた結果は保存して使い回し、日がたったら日程表を確かめ直す。"""
    import asyncio

    key = (handbook.CACHE_DIR, year)
    quarters = await handbook.quarter_dates(year)
    if quarters is None:
        return None
    # クォーターの日付が変わっていたら(日程表の差し替え)、覚えている授業日は使わない
    mem = _MEMORY.get(key)
    if mem is not None and monotonic() < mem[0] and (mem[1] is None or check_class_days(mem[1], quarters)):
        return mem[1]

    def remember(days: dict[date, dict] | None, until: float) -> dict[date, dict] | None:
        _MEMORY[key] = (until, days)
        return days

    cache = handbook.CACHE_DIR / f"class_days_{year}_v{CACHE_VERSION}.json"
    old = None
    try:
        days = {date.fromisoformat(k): v for k, v in json.loads(cache.read_text(encoding="utf-8")).items()}
        if check_class_days(days, quarters):
            old = days
            if not handbook.is_stale(cache):
                return remember(days, handbook.fresh_until(cache))
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        pass
    retry = monotonic() + handbook.RETRY_S
    try:
        item = handbook.pick((await handbook.list_handbooks(year))["items"], f"{year}年度授業日程表")
        await handbook.pages_of(item)  # PDF を保存させる
    except PortalError:
        return remember(old, retry)  # 確かめられなかっただけなら、前に読めたものを使う
    pdf = handbook.pdf_path(item)
    try:
        days = await asyncio.to_thread(lambda: read_class_days(*read_page(pdf), year))
    except Exception:
        days = None  # 表の作りが変わったなど
    if not check_class_days(days, quarters):
        return remember(None, retry)
    handbook._write_atomic(cache, json.dumps({d.isoformat(): v for d, v in days.items()}, ensure_ascii=False).encode("utf-8"))
    return remember(days, monotonic() + handbook.CACHE_TTL_S)


# ------------------------------------------------------------------ カレンダー(.ics)


def is_on_demand(course: dict) -> bool:
    """決まった時刻のないオンデマンドの回(教室がなく、授業名に「遠隔(オ)」があるもの)。"""
    return not course.get("room") and "遠隔(オ)" in unicodedata.normalize("NFKC", course.get("name") or "")


def plain_name(name: str) -> str:
    """授業名から後ろの [情報]【ABC】[対面] などを除く。"""
    return re.sub(r"\s*[\[【［].*$", "", name or "").strip() or (name or "")


def class_time(course: dict, classes: list[dict]) -> tuple[str, str] | None:
    period = course.get("period")
    if period == 3 and "連続" in (course.get("name") or "") and any(
            c.get("period") == 2 and c.get("day") == course.get("day") and c.get("code") == course.get("code") for c in classes):
        return CONSECUTIVE_THIRD
    return PERIODS.get(period)


def _location(course: dict) -> str:
    if not course.get("room") and "遠隔" in f"{course.get('campus')}{course.get('name')}":
        return "遠隔"
    return " ".join(x for x in (course.get("room"), course.get("campus")) if x)


def class_events(classes: list[dict], quarter: int, quarters: dict[int, dict[str, str]],
                 days: dict[date, dict], start: date, end: date) -> list[dict]:
    """時間割 classes を、start〜end の実際の授業日の予定にする。"""
    events = []
    for day, value in sorted(days.items()):
        if not start <= day <= end or quarter_of(day, quarters) != quarter:
            continue
        for c in classes:
            if c.get("day") != weekday_of(day, value) or not held(value, quarter, "複数学期" in (c.get("note") or "")):
                continue
            hours = class_time(c, classes)
            if hours is None:
                continue
            notes = [f"担当: {'、'.join(c.get('teachers') or [])}", f"授業コード: {c.get('code')}", c.get("name") or ""]
            if "as_weekday" in value:
                notes.insert(0, f"この日は{value['as_weekday']}曜の授業を行う日")
            events.append({
                "uid": f"class-{c.get('code') or c.get('name')}-{day.isoformat()}-{c.get('period')}",
                "start": datetime.combine(day, time.fromisoformat(hours[0])),
                "end": datetime.combine(day, time.fromisoformat(hours[1])),
                "title": plain_name(c.get("name") or ""),
                "location": _location(c),
                "description": "\n".join(notes),
            })
    return events


def deadline_events(assignments: list[dict]) -> list[dict]:
    """課題の期限を、期限の30分前から期限までの予定にする。"""
    events = []
    for a in assignments:
        if not a.get("deadline"):
            continue
        due = datetime.fromisoformat(a["deadline"])
        events.append({
            "uid": f"deadline-{a.get('material_id') or '|'.join(str(a.get(k)) for k in ('course', 'title', 'deadline'))}",
            "start": due - timedelta(minutes=30), "end": due,
            "title": f"【締切】{a.get('course')}: {a.get('title')}",
            "location": "Ku-LMS",
            "description": f"{a.get('kind')} / 期限 {a.get('deadline_text') or a['deadline']} / 出力時の状況: {a.get('status')}",
        })
    return events


def _escape(value: str) -> str:
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return "\\n".join(value.splitlines())


def _fold(line: str) -> str:
    """1行を75バイトまでに折り返す(文字の途中では切らない)。"""
    out, size = [], 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > 75:
            out.append("\r\n ")
            size = 1
        out.append(ch)
        size += n
    return "".join(out)


def build_ics(events: list[dict], name: str, now: datetime) -> str:
    """予定(日本時間)を iCalendar にする。時刻は UTC で書くので、どのカレンダーでも日本時間で正しく表示される。"""
    def stamp(value: datetime) -> str:
        return (value - timedelta(hours=9)).strftime("%Y%m%dT%H%M%SZ")

    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//KU-PORT MCP//JA", "CALSCALE:GREGORIAN",
             f"X-WR-CALNAME:{_escape(name)}", "X-WR-TIMEZONE:Asia/Tokyo"]
    for e in events:
        uid = hashlib.sha256(e["uid"].encode("utf-8")).hexdigest()[:32]
        lines += ["BEGIN:VEVENT", f"UID:{uid}@kuport-mcp", f"DTSTAMP:{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
                  f"DTSTART:{stamp(e['start'])}", f"DTEND:{stamp(e['end'])}", f"SUMMARY:{_escape(e['title'])}",
                  f"LOCATION:{_escape(e['location'])}", f"DESCRIPTION:{_escape(e['description'])}", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
