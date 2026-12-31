"""学生便覧・学修便覧(大学の公開サイトの PDF)の一覧・検索。

- 一覧は https://www.kogakuin.ac.jp/student/syllabus_binran/ の年度別ページから PDF のリンクを集める(ログイン不要)。
- PDF は downloads/handbook/ に保存し、抜き出した文字もページごとに .json で保存して使い回す(1冊の抽出に数秒かかるため)。
- 大学が PDF を差し替えることがあるので、使うときに前の確認から CACHE_TTL_S 以上たっていれば、変わっていないかを確かめる
  (変わっていなければ中身は受け取らない。確かめられなければ保存済みのものを使う)。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import uuid
import urllib.request
from pathlib import Path

from bs4 import BeautifulSoup

from .portal import ROOT, PortalError

BASE = "https://www.kogakuin.ac.jp/student/syllabus_binran/"
INDEX = BASE + "binran.html"
CACHE_DIR = ROOT / "downloads" / "handbook"
USER_AGENT = "Mozilla/5.0 (compatible; KU-PORT-MCP)"
MAX_PDF_BYTES = 60 * 1024 * 1024
CACHE_TTL_S = 7 * 24 * 3600.0
# 確かめられなかった・読めなかったときに、次に大学のサイトへ取りに行くまでの時間
RETRY_S = 3600.0
# 更新を確かめられなかった PDF → 次に試してよい時刻(monotonic)
_REFRESH_RETRY: dict[Path, float] = {}


def _fetch(url: str, modified: str | None = None) -> tuple[bytes | None, str | None]:
    """url の (中身, Last-Modified)。modified(前回の Last-Modified)から変わっていなければ、中身は None。"""
    headers = {"User-Agent": USER_AGENT, **({"If-Modified-Since": modified} if modified else {})}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as res:
            data = res.read(MAX_PDF_BYTES + 1)
            modified = res.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304 and modified:
            return None, modified
        raise
    if len(data) > MAX_PDF_BYTES:
        raise PortalError(f"ファイルが大きすぎます: {url}")
    return data, modified


def _get(url: str) -> bytes:
    return _fetch(url)[0]


def is_stale(path: Path) -> bool:
    """保存したファイルが、確かめ直す時期を過ぎているか。"""
    return time.time() - path.stat().st_mtime > CACHE_TTL_S


async def _get_text(url: str) -> str:
    try:
        return (await asyncio.to_thread(_get, url)).decode("utf-8", "replace")
    except PortalError:
        raise
    except Exception as e:
        raise PortalError(f"大学のサイトに接続できませんでした: {type(e).__name__}: {e}") from e


def _norm(text: str) -> str:
    """検索用に、全角半角をそろえ(NFKC)、空白と改行を除く(PDF の文字は途中で改行や空白が入りやすい)。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).casefold()


def parse_year_pages(html: str) -> dict[int, str]:
    """便覧一覧ページから、学部の年度別ページの URL(年度 → URL)。"""
    soup = BeautifulSoup(html, "html.parser")
    years: dict[int, str] = {}
    for a in soup.find_all("a", href=True):
        m = re.fullmatch(r"(\d{4})年度\s*学生便覧・学修便覧", a.get_text(" ", strip=True))
        if m and "#" not in a["href"]:
            years.setdefault(int(m.group(1)), urllib.parse.urljoin(INDEX, a["href"]))
    return years


def parse_pdf_links(html: str, page_url: str) -> list[dict]:
    """年度別ページの PDF リンク。直前の見出し(学部名・「学修便覧」など)を section にする。"""
    soup = BeautifulSoup(html, "html.parser")
    items = []
    for a in soup.find_all("a", href=True):
        if ".pdf" not in a["href"].lower():
            continue
        heading = a.find_previous(["h2", "h3", "h4"])
        title = re.sub(r"\s*\[[\d.,]+\s*[KM]B\]\s*$", "", a.get_text(" ", strip=True))
        items.append({
            "section": heading.get_text(" ", strip=True) if heading else None,
            "title": title,
            "url": urllib.parse.urljoin(page_url, a["href"]),
        })
    return items


async def list_handbooks(year: int | None = None) -> dict:
    years = parse_year_pages(await _get_text(INDEX))
    if not years:
        raise PortalError("学生便覧の一覧ページを読み取れませんでした。大学のサイトの構成が変わった可能性があります。")
    target = max(years) if year is None else year
    if target not in years:
        raise PortalError(f"{target}年度の便覧はありません。ある年度: {', '.join(map(str, sorted(years, reverse=True)))}")
    page = years[target]
    return {"year": target, "years": sorted(years, reverse=True), "page": page,
            "items": parse_pdf_links(await _get_text(page), page)}


def label(item: dict) -> str:
    """便覧の表示名(「見出し/題名」)。この形のまま pick に渡しても選べる。"""
    return f"{item['section']}/{item['title']}" if item.get("section") else item["title"]


def pick(items: list[dict], name: str) -> dict:
    """title(学科名など)が name に合う PDF を1つ選ぶ。完全一致 → 部分一致の順で、1つに決まらなければエラー。"""
    key = _norm(name).replace("/", "")
    if not key:
        raise PortalError("document(便覧の名前)を指定してください。")
    exact = [it for it in items if _norm(it["title"]) == key or _norm(label(it)).replace("/", "") == key]
    if len(exact) == 1:
        return exact[0]
    partial = [it for it in items if key in _norm(label(it)).replace("/", "")]
    if len(partial) == 1:
        return partial[0]
    choices = ", ".join(label(it) for it in (partial or items))
    raise PortalError(f"「{name}」に合う便覧を1つに決められません。候補: {choices}")


def _extract(pdf: Path) -> list[str]:
    from pypdf import PdfReader

    return [page.extract_text() or "" for page in PdfReader(str(pdf)).pages]


def pdf_path(item: dict) -> Path:
    """PDF の保存先。年度が違っても同じファイル名の PDF があるので、URL のパス全体からファイル名を作る。"""
    path = urllib.parse.urlsplit(item["url"]).path.strip("/")
    return CACHE_DIR / (re.sub(r"[^\w.-]", "_", path) or "handbook.pdf")


def _save_modified(pdf: Path, modified: str | None) -> None:
    """PDF の Last-Modified を隣に控える(次に確かめるときに、サーバーへそのまま送り返す)。"""
    note = pdf.with_suffix(".modified")
    if modified:
        _write_atomic(note, modified.encode("ascii", "ignore"))
    else:
        note.unlink(missing_ok=True)


async def _refresh(url: str, pdf: Path, cache: Path) -> list[str] | None:
    """大学のサイトの PDF が変わっていれば、保存済みのものを入れ替えて新しい文字を返す。変わっていないか、確かめられなければ None。"""
    new = pdf.with_name(f"{pdf.stem}.{uuid.uuid4().hex[:8]}.new.pdf")
    try:
        note = pdf.with_suffix(".modified")
        known = note.read_text(encoding="ascii").strip() if pdf.exists() and note.exists() else None
        data, modified = await asyncio.to_thread(_fetch, url, known)
        if data is None or (pdf.exists() and data == pdf.read_bytes()):
            _save_modified(pdf, modified)
            cache.touch()
            return None
        # 新しいほうを読めると確かめてから入れ替える
        new.write_bytes(data)
        pages = await asyncio.to_thread(_extract, new)
        new.replace(pdf)
        _save_modified(pdf, modified)
        _write_atomic(cache, json.dumps(pages, ensure_ascii=False).encode("utf-8"))
        return pages
    except Exception:
        _REFRESH_RETRY[pdf] = time.monotonic() + RETRY_S
        return None
    finally:
        new.unlink(missing_ok=True)


async def pages_of(item: dict) -> list[str]:
    """PDF の各ページの文字(保存済みならそれを使う。前の確認から日がたっていれば、差し替えられていないか確かめる)。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    pdf = pdf_path(item)
    cache = pdf.with_suffix(".json")
    if cache.exists():
        try:
            pages = json.loads(cache.read_text(encoding="utf-8"))
            if is_stale(cache) and time.monotonic() >= _REFRESH_RETRY.get(pdf, 0.0):
                return await _refresh(item["url"], pdf, cache) or pages
            return pages
        except (OSError, ValueError):
            cache.unlink(missing_ok=True)  # 壊れていたら作り直す
    for attempt in range(2):
        if not pdf.exists():
            try:
                data, modified = await asyncio.to_thread(_fetch, item["url"])
            except PortalError:
                raise
            except Exception as e:
                raise PortalError(f"便覧の PDF を取得できませんでした: {type(e).__name__}: {e}") from e
            _write_atomic(pdf, data)
            _save_modified(pdf, modified)
        try:
            pages = await asyncio.to_thread(_extract, pdf)
            break
        except Exception as e:
            pdf.unlink(missing_ok=True)  # 途中で切れた PDF などは消して取り直す
            if attempt == 1:
                raise PortalError(f"便覧の PDF から文字を抜き出せませんでした: {type(e).__name__}: {e}") from e
    _write_atomic(cache, json.dumps(pages, ensure_ascii=False).encode("utf-8"))
    return pages


def _write_atomic(path: Path, data: bytes) -> None:
    # 複数のクライアントが同時に同じファイルを作ることがあるので、一時ファイルの名前は毎回変える
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def search_pages(pages: list[str], keyword: str, limit: int = 8, width: int = 160) -> list[dict]:
    """keyword(空白区切りで AND)をすべて含むページと、最初の語の前後の抜粋。
    語が多く出てくるページほど前に並べる(目次のように語が1回ずつ並ぶだけのページが先に来ないように)。"""
    terms = [_norm(t) for t in keyword.split() if _norm(t)]
    hits = []
    for number, text in enumerate(pages, start=1):
        flat = _norm(text)
        if not terms or not all(t in flat for t in terms):
            continue
        i = flat.find(terms[0])
        score = sum(flat.count(t) for t in terms)
        hits.append({"page": number, "matches": score,
                     "excerpt": flat[max(0, i - width): i + len(terms[0]) + width]})
    hits.sort(key=lambda h: (-h["matches"], h["page"]))
    return hits[:limit]


# ------------------------------------------------------------------ 授業日程表(クォーターの日付)

# 「授業開始」「科目成績発表」の行の日付が何月かは、表の作りから決まっている(年度ごとの PDF でも同じ並び)。
# (クォーター, 表の文言, 月, 翌年か)。成績発表は 2025 年度以前の表にはない。
_QUARTER_STARTS = [
    (1, r"1Q[・･\s]*前期\s*授業開始", 4, False),
    (2, r"2Q\s*授業開始", 6, False),
    (3, r"3Q[・･\s]*後期\s*授業開始", 9, False),
    (4, r"4Q\s*授業開始", 11, False),
]
_QUARTER_RESULTS = [
    (1, r"1Q\s*科目成績発表", 6, False),
    (2, r"2Q[・･\s]*前期\s*科目成績発表", 9, False),
    (3, r"3Q\s*科目成績発表", 11, False),
    (4, r"4Q[・･\s]*後期\s*科目成績発表", 3, True),
]
# (CACHE_DIR, year) → (いつまで使うか(monotonic), dates or None)。未公開・解析失敗(None)のときも、毎回大学サイトへ取りに行かないように覚える
_QUARTER_CACHE: dict[tuple[Path, int], tuple[float, dict[int, dict[str, str]] | None]] = {}


def _marked_day(flat: str, pattern: str, year: int, month: int):
    """「<日> <文言>」の日付。見つからない・1つに決まらない・ありえない日付なら None。"""
    from datetime import date

    found = {int(d) for d in re.findall(rf"(?<!\d)(\d{{1,2}})\s+{pattern}", flat)}
    if len(found) != 1:
        return None
    try:
        return date(year, month, found.pop())
    except ValueError:
        return None


def parse_quarter_dates(text: str, year: int) -> dict[int, dict[str, str]] | None:
    """授業日程表の文字から、各クォーターの授業開始日(start)と終わり(end) → {1: {"start": "2026-04-07", "end": "2026-06-04"}, …}。
    end は成績発表日。表に成績発表がなければ次のクォーターの授業開始日の前日(4Q は年度末の 3/31)。
    授業開始日が1つでも読めないか、日付の順番がおかしければ None(表の作りが変わったとみなす)。"""
    from datetime import date, timedelta

    flat = unicodedata.normalize("NFKC", text or "")
    starts = {q: _marked_day(flat, pat, year + nxt, month) for q, pat, month, nxt in _QUARTER_STARTS}
    if None in starts.values():
        return None
    out: dict[int, dict[str, str]] = {}
    for q, pat, month, nxt in _QUARTER_RESULTS:
        end = _marked_day(flat, pat, year + nxt, month)
        if end is None:
            end = starts[q + 1] - timedelta(days=1) if q < 4 else date(year + 1, 3, 31)
        out[q] = {"start": starts[q].isoformat(), "end": end.isoformat()}
    order = [out[q][k] for q in (1, 2, 3, 4) for k in ("start", "end")]
    return out if order == sorted(order) and len(set(order)) == len(order) else None


def _valid_quarter_dates(raw: object) -> dict[int, dict[str, str]] | None:
    """キャッシュから読んだ日程データの形と日付を検証し、{1..4: {"start": ..., "end": ...}} に整える。"""
    from datetime import date

    if not isinstance(raw, dict):
        return None
    out: dict[int, dict[str, str]] = {}
    try:
        for q in (1, 2, 3, 4):
            entry = raw.get(q) if q in raw else raw.get(str(q))
            if not isinstance(entry, dict):
                return None
            start, end = entry["start"], entry["end"]
            if not isinstance(start, str) or not isinstance(end, str):
                return None
            date.fromisoformat(start)
            date.fromisoformat(end)
            out[q] = {"start": start, "end": end}
    except (KeyError, TypeError, ValueError):
        return None
    return out


def fresh_until(path: Path) -> float:
    """保存したファイルを、確かめ直さずに使ってよい期限(monotonic)。"""
    return time.monotonic() + CACHE_TTL_S - (time.time() - path.stat().st_mtime)


async def quarter_dates(year: int) -> dict[int, dict[str, str]] | None:
    """year 年度の授業日程表(大学の公開サイトの PDF)から各クォーターの日付を読む。読めた結果は保存して使い回し、
    日がたったら日程表を確かめ直す。日程表がまだない・読めないときは None。"""
    key = (CACHE_DIR, year)
    mem = _QUARTER_CACHE.get(key)
    if mem is not None and time.monotonic() < mem[0]:
        return mem[1]
    cache = CACHE_DIR / f"quarters_{year}.json"
    old = None
    if cache.exists():
        try:
            old = _valid_quarter_dates(json.loads(cache.read_text(encoding="utf-8")))
            if old is None:
                cache.unlink(missing_ok=True)
            elif not is_stale(cache):
                _QUARTER_CACHE[key] = (fresh_until(cache), old)
                return old
        except (OSError, ValueError, TypeError, AttributeError):
            cache.unlink(missing_ok=True)
    try:
        listing = await list_handbooks(year)
        item = pick(listing["items"], f"{year}年度授業日程表")
        pages = await pages_of(item)
    except PortalError:
        # 確かめられなかっただけなら、前に読めた日付を使う
        _QUARTER_CACHE[key] = (time.monotonic() + RETRY_S, old)
        return old
    dates = parse_quarter_dates("\n".join(pages), year)
    if dates is not None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _write_atomic(cache, json.dumps(dates, ensure_ascii=False).encode("utf-8"))
    _QUARTER_CACHE[key] = (time.monotonic() + (RETRY_S if dates is None else CACHE_TTL_S), dates)
    return dates
