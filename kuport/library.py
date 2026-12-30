"""学術情報センター 工手の泉(図書館 OPAC・お知らせ・開館カレンダー、ICT サービスのお知らせ)の操作と解析。

- 蔵書検索・書誌詳細・お知らせ(RSS)・開館カレンダー(公開 Google カレンダーの iCal)・ICT サービスのお知らせは
  ログイン不要なので、ブラウザを使わず HTTP で取る(速く、他のクライアントとのプロファイルの取り合いも起きない)。
- 利用状況(貸出・予約)と予約依頼は統合認証でのログインが要るので、Ku-Port と同じブラウザで操作する。
"""

from __future__ import annotations

import asyncio
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date as Date, datetime, timedelta, timezone

from bs4 import BeautifulSoup, Comment, Tag
from playwright.async_api import Page

from .portal import NAV_TIMEOUT_MS, LoginRequired, Portal, PortalError, manual_login_instructions

OPAC = "https://izumi.lib.kogakuin.ac.jp/webopac"
OPAC_HOST = "izumi.lib.kogakuin.ac.jp"
ASK_MENU = f"{OPAC}/cattab.do?svcaction=AskMenu"
NEWS_RSS = "https://izumilib.kogakuin.ac.jp/topics/topics/index.xml?frame_id=514"
ICT_TOP = "https://www.cc.kogakuin.ac.jp/"
USER_AGENT = "Mozilla/5.0 (compatible; KU-PORT-MCP)"

CAMPUS_CODES = {"新宿": "01", "八王子": "02", "倉庫": "03"}
MATERIAL_CODES = {"図書": "bk", "雑誌": "sr", "視聴覚": "av", "学位論文": "dt", "電子ブック": "eb"}
SORT_KEYS = {
    "新しい順": "syear,sauth/DESC,DESC", "古い順": "syear,sauth/ASC,ASC",
    "タイトル順": "stitle,sauth/ASC,ASC", "著者名順": "sauth,stitle/ASC,ASC", "利用度順": "scircle,sauth/DESC,DESC",
}
ICON_TYPES = {"tosyo": "図書", "zassi": "雑誌", "zasshi": "雑誌", "denshibook": "電子ブック", "av": "視聴覚"}

# 開館カレンダー(工手の泉サイトの「開館カレンダー」ページに埋め込まれた公開 Google カレンダー)
_GCAL = "https://calendar.google.com/calendar/ical/{}%40group.calendar.google.com/public/basic.ics"
LIBRARY_CALENDARS = {
    "新宿": {
        "通常開館": "sn9mpb6hcbv6jojbui42hvgfn4",
        "短縮開館": "3275uj1qg7h5vk4i72bkm7u510",
        "閉館": "ttnvr608gpopl63v43qvmdjusk",
        "定期試験期間": "5c875a608f32be3aa699161849b71f56def7b10dbbaa6cc4645a5780724227d0",
    },
    "八王子": {
        "通常開館": "75d9ldvcb4ond3c6ccqf79tv8g",
        "短縮開館": "49mrkmgmlbo3q6n1e4adh2e8a0",
        "閉館": "m9mv6i1n8t706nur0cn5gpli0k",
        "定期試験期間": "5d48c4fcde9bb4c20a4bc6a0fc8e6450f5fedf55d891565a4379eefa44929f80",
    },
}
# 1日に複数の予定があるときの「その日の状態」の決め方(閉館を最優先)
_STATUS_ORDER = ["閉館", "短縮開館", "通常開館"]
WEEKDAYS = "月火水木金土日"
JST = timezone(timedelta(hours=9))
# 公開 Google カレンダーの iCal キャッシュ(カレンダー ID → (取得時刻, テキスト))
_ICAL_CACHE: dict[str, tuple[float, str]] = {}
_ICAL_TTL_S = 600.0


def _clean(value: str | None) -> str:
    return re.sub(r"[\s　]+", " ", value or "").strip()


def _text(node: Tag | None) -> str:
    return _clean(node.get_text(" ")) if node else ""


def _soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup


async def _http_get(url: str) -> str:
    def fetch() -> str:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as res:
            charset = res.headers.get_content_charset() or "utf-8"
            return res.read().decode(charset, "replace")
    try:
        return await asyncio.to_thread(fetch)
    except Exception as e:
        raise PortalError(f"{urllib.parse.urlsplit(url).netloc} に接続できませんでした: {type(e).__name__}: {e}") from e


# ------------------------------------------------------------------ OPAC の解析


def parse_opac_search(html: str) -> dict:
    """蔵書検索の結果一覧(ctlsrh.do)。"""
    soup = _soup(html)
    page_text = soup.get_text(" ")
    m = re.search(r"([\d,]+)件～([\d,]+)件（全([\d,]+)件）", page_text)
    items = []
    for row in soup.select("tr"):
        box = row.find("input", attrs={"name": "bibid"})
        title = row.select_one("h3.opac_book_title a")
        # 表が入れ子なので、外側の行(中に行を含むもの)は数えない
        if box is None or title is None or row.find("tr") is not None:
            continue
        biblio = _text(row.select_one(".opac_book_bibliograph"))
        items.append({
            "no": int(n) if (n := _text(row.select_one(".opac_list_no_area"))).isdigit() else n,
            "bibid": box.get("value"),
            "title": _text(title),
            "bibliography": biblio,
            "type": _kind(row, biblio),
        })
    if not items and soup.select_one("table.opac_syosi_list") is not None:
        # 1件だけ見つかったときは、一覧ではなくその資料の書誌詳細のページが返ってくる
        bibid = re.search(r"<([A-Z]{2}\d+)>", page_text)
        biblio = re.sub(r"\s*<[A-Z]{2}\d+>\s*", " ", _text(soup.select_one(".opac_book_bibliograph"))).strip()
        items.append({
            "no": 1,
            "bibid": bibid.group(1) if bibid else None,
            "title": _text(soup.select_one("h3.opac_book_title")),
            "bibliography": biblio,
            "type": _kind(soup, biblio),
        })
        return {"total": 1, "range": [1, 1], "items": items}
    no_hit = "該当する資料はありません" in page_text or "該当データがありません" in page_text
    return {
        "total": _int(m.group(3)) if m else (0 if no_hit or not items else len(items)),
        "range": [_int(m.group(1)), _int(m.group(2))] if m else None,
        "items": items,
    }


def _kind(node: Tag | BeautifulSoup, biblio: str) -> str | None:
    """資料の種類(図書・雑誌・電子ブックなど)。アイコンの画像名から決める。"""
    icon = node.select_one("img.opac_icon_bookind")
    kind = None
    if icon is not None:
        name = re.search(r"icon_([a-z_]+)\.png", icon.get("src", ""))
        kind = ICON_TYPES.get(name.group(1), name.group(1)) if name else None
    if "electronic bk" in biblio and kind == "図書":
        kind = "電子ブック"
    return kind


def _int(text: str) -> int:
    return int(text.replace(",", ""))


def parse_title_rows(html: str) -> list[dict]:
    """新着案内・貸出ランキングの一覧。書名・書誌・bibid と、行頭の番号(ランキングなら順位)・貸出回数。"""
    soup = _soup(html)
    items = []
    for title in soup.select("h3.opac_book_title"):
        row = title.find_parent("tr")
        if row is None:
            continue
        link = title.find("a")
        found = re.search(r"'([A-Z]{2}\d{6,})'", (link.get("onclick") or "") if link else "")
        box = row.find("input", attrs={"name": "bibid"})
        head = _text(row.find("th"))
        # 貸出回数は書名・書誌以外の部分にある(書名の「第1回」などを拾わない)
        rest = _text(row)
        for part in (_text(title), _text(row.select_one(".opac_book_bibliograph"))):
            rest = rest.replace(part, " ") if part else rest
        times = re.search(r"(?<![\d第])(\d+)\s*回(?!目)", rest)
        items.append({
            "rank": int(head) if head.isdigit() else None,
            "bibid": box.get("value") if box else (found.group(1) if found else None),
            "title": _text(title),
            "bibliography": _text(row.select_one(".opac_book_bibliograph")),
            "loans": int(times.group(1)) if times else None,
        })
    return items


def parse_articles(html: str) -> dict:
    """論文・外部データベースの横断検索(sctabsrh.do)。書名・書誌と、外部サイト(NDL サーチ・CiNii など)の詳細 URL。"""
    soup = _soup(html)
    text = soup.get_text(" ")
    m = re.search(r"(\d+)件～(\d+)件（HIT\s*([\d,]+)\s*:\s*GET\s*([\d,]+)）", text)
    items = []
    for title in soup.select("h3.opac_book_title"):
        link = title.find("a")
        url = re.search(r"scDtlurlCheck\('([^']+)'\)", (link.get("onclick") or "") if link else "")
        biblio = title.find_next(class_=re.compile("opac_book_bibliograph|opac_book_summary"))
        biblio_text = _text(biblio) if biblio is not None and biblio.find_previous("h3") is title else ""
        if not biblio_text:
            # 書誌は見出しの直後の文字列に入っている(「著者--出版社--年」)。次の資料の見出しより後は見ない
            sib = title.find_next(string=re.compile(r"--"))
            if sib is not None and sib.find_previous("h3", class_="opac_book_title") is title:
                biblio_text = _clean(str(sib))
        items.append({"title": _text(title), "bibliography": biblio_text[:300], "url": url.group(1) if url else None})
    return {
        "hits": int(m.group(3).replace(",", "")) if m else None,
        "retrievable": int(m.group(4).replace(",", "")) if m else None,
        "range": [int(m.group(1)), int(m.group(2))] if m else None,
        "items": items,
    }


def parse_loan_history(html: str) -> dict:
    """貸出履歴一覧(hislst.do)。"""
    soup = _soup(html)
    m = re.search(r"([\d,]+)件～([\d,]+)件（全([\d,]+)件）", soup.get_text(" "))
    table = _header_table(soup, "No.")
    items = []
    if table is not None:
        heads = [_text(th) for th in table.find_all("th")]
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 3:
                continue
            row = {h: _text(td) for h, td in zip(heads, tds) if h}
            items.append({"loaned_on": row.get("貸出日"), "volume": row.get("巻号") or None,
                          "bibliography": row.get("書誌事項")})
    return {"total": _int(m.group(3)) if m else len(items), "items": items}


def _header_table(soup: BeautifulSoup, first: str) -> Tag | None:
    """最初の見出しが first の、いちばん内側の表(入れ子の外枠の表を避ける)。"""
    for table in soup.find_all("table"):
        heads = [_text(th) for th in table.find_all("th")]
        if heads and heads[0] == first and not table.find("table"):
            return table
    return None


def parse_opac_detail(html: str) -> dict | None:
    """書誌詳細(catdbl.do)。書誌事項と所蔵一覧(所蔵館・配置場所・請求記号・状態・返却予定日・予約人数)。"""
    soup = _soup(html)
    syosi = soup.select_one("table.opac_syosi_list")
    if syosi is None:
        return None
    bib: dict[str, str] = {}
    for tr in syosi.find_all("tr"):
        th, td = tr.find("th"), tr.find("td")
        if th is None or td is None or td.find("table"):
            continue
        key, value = _text(th), _clean(td.get_text(" / ") if td.find("br") else td.get_text(" "))
        value = re.sub(r"( / )+", " / ", value).strip(" /")
        if key and value:
            bib[key] = f"{bib[key]} | {value}" if key in bib and value not in bib[key] else value
    # 巻号情報の中の ISBN などは入れ子の表にある
    for inner in syosi.find_all("table"):
        for tr in inner.find_all("tr"):
            for th, td in zip(tr.find_all("th"), tr.find_all("td")):
                if _text(th) and _text(td):
                    bib.setdefault(_text(th), _text(td))

    holdings = []
    table = _header_table(soup, "No.")
    if table is not None:
        heads = [_text(th) for th in table.find_all("th")]
        for tr in table.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < len(heads) - 1:
                continue
            row = {h: _text(td) for h, td in zip(heads, tds) if h and h not in ("WEB書棚",)}
            link = tr.find(onclick=re.compile(r"opacCatdhl"))
            hl = re.search(r"'(HL\d+)'", link.get("onclick", "")) if link else None
            holdings.append({
                "no": row.get("No."), "volume": row.get("巻号") or None, "library": row.get("所蔵館"),
                "location": row.get("配置場所"), "call_number": row.get("請求記号"), "item_id": row.get("資料ID"),
                "status": row.get("状態") or "在架(貸出可)の可能性", "due": row.get("返却予定日") or None,
                "reservations": row.get("予約"),
                "_holid": hl.group(1) if hl else None,
            })
    bibid = re.search(r"<([A-Z]{2}\d+)>", soup.get_text())
    return {
        "bibid": bibid.group(1) if bibid else None,
        "title": bib.get("標題および責任表示"),
        "publication": bib.get("出版・頒布事項"),
        "physical": bib.get("形態事項"),
        "isbn": bib.get("ISBN"),
        "details": bib,
        "holdings": holdings,
    }


def parse_usage(html: str) -> dict:
    """利用状況一覧(asklst.do)。見出し(お知らせ・貸出・予約・…)ごとに、文と表の行をまとめる。"""
    soup = _soup(html)
    sections = []
    for h3 in soup.find_all("h3"):
        name = _text(h3)
        if "利用者情報" in name:
            continue
        lines: list[str] = []
        rows: list[dict] = []
        for sib in h3.find_all_next():
            if sib.name == "h3":
                break
            if sib.name == "table" and sib.find_parent("table") is None:
                heads = [_text(th) for th in sib.find_all("th")]
                for tr in sib.find_all("tr"):
                    tds = tr.find_all("td")
                    if tds and heads:
                        rows.append({h or f"列{i}": _text(td) for i, (h, td) in enumerate(zip(heads, tds))})
                    elif tds:
                        rows.append({f"列{i}": _text(td) for i, td in enumerate(tds)})
            elif sib.name == "p" and sib.find_parent("table") is None:
                t = _text(sib)
                if t and "このページのTOP" not in t:
                    lines.append(t)
        sections.append({"name": re.sub(r"^学術情報センター工手の泉 から .*さんへの", "", name), "lines": lines, "rows": rows})
    return {"sections": sections}


# ------------------------------------------------------------------ お知らせ・カレンダー


def parse_news_rss(xml_text: str) -> list[dict]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise PortalError(f"図書館のお知らせ(RSS)を読み取れませんでした(メンテナンス中の可能性があります): {e}") from e
    items = []
    for item in root.iter("item"):
        desc = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ")
        items.append({
            "title": _clean(item.findtext("title")),
            "link": item.findtext("link"),
            "date": item.findtext("pubDate"),
            "summary": _clean(desc)[:300],
        })
    return items


def parse_ict_top(html: str) -> dict:
    """ICT サービスのトップにある「障害＆メンテナンス」「お知らせ」の一覧(コメントアウトされた古いものは除く)。"""
    soup = BeautifulSoup(html, "html.parser")
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    result = {}
    for h2 in soup.select("h2.page_title"):
        box = h2.find_next("div", id="news")
        if box is None:
            continue
        items = []
        for a in box.find_all("a"):
            prev = a.previous_sibling
            date = re.search(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", str(prev or ""))
            items.append({
                "date": f"{date.group(1)}-{int(date.group(2)):02d}-{int(date.group(3)):02d}" if date else None,
                "title": _text(a),
                "url": urllib.parse.urljoin(ICT_TOP, a.get("href", "")),
            })
        result[_text(h2)] = items
    return result


def parse_ict_notice(html: str, anchor: str) -> str | None:
    """お知らせ一覧ページ(notice/info-YYYY.html)から、id=anchor の項目の本文。"""
    soup = _soup(html)
    dt = soup.find("dt", id=anchor)
    dd = dt.find_next_sibling("dd") if dt else None
    return _clean(dd.get_text(" ")) if dd else None


def _span(start, end) -> list[Date]:
    """予定が掛かる日(日本時間)の一覧。終日の予定は DTEND の日を含まず、時刻つきの予定は終了時刻の日も含む。"""
    if isinstance(start, datetime):
        s = (start.astimezone(JST) if start.tzinfo else start).date()
        e_dt = end if isinstance(end, datetime) else start
        e_dt = e_dt.astimezone(JST) if e_dt.tzinfo else e_dt
        # ちょうど 0:00 に終わる予定は前日までとみなす
        e = e_dt.date() if e_dt.time() != datetime.min.time() or e_dt.date() == s else e_dt.date() - timedelta(days=1)
        return [s + timedelta(days=i) for i in range((e - s).days + 1)]
    e = end if end is not None and not isinstance(end, datetime) else start + timedelta(days=1)
    return [start + timedelta(days=i) for i in range(max((e - start).days, 1))]


async def _get_ical(cid: str) -> str:
    now = time.monotonic()
    hit = _ICAL_CACHE.get(cid)
    if hit and now - hit[0] < _ICAL_TTL_S:
        return hit[1]
    text = await _http_get(_GCAL.format(cid))
    # エラーのページが返ってきたときは覚えない(覚えると10分間そのエラーのままになる)
    if "BEGIN:VCALENDAR" in text[:1000]:
        _ICAL_CACHE[cid] = (time.monotonic(), text)
    return text


async def library_calendar(campus: str, start: Date, days: int) -> list[dict]:
    import icalendar
    import recurring_ical_events

    cals = LIBRARY_CALENDARS[campus]
    texts = await asyncio.gather(*(_get_ical(cid) for cid in cals.values()))
    end = start + timedelta(days=days)
    by_day: dict[Date, set[str]] = {start + timedelta(days=i): set() for i in range(days)}
    for kind, text in zip(cals, texts):
        cal = icalendar.Calendar.from_ical(text)
        for ev in recurring_ical_events.of(cal).between(start, end):
            end_prop = ev.get("DTEND")
            for d in _span(ev.get("DTSTART").dt, end_prop.dt if end_prop else None):
                if d in by_day:
                    by_day[d].add(kind)
    result = []
    for d, kinds in by_day.items():
        status = next((k for k in _STATUS_ORDER if k in kinds), "不明(カレンダーに登録なし)")
        result.append({
            "date": d.isoformat(), "weekday": WEEKDAYS[d.weekday()], "status": status,
            "exam_period": "定期試験期間" in kinds,
        })
    return result


# ------------------------------------------------------------------ ログインが要る操作


class Library:
    def __init__(self, portal: Portal) -> None:
        self.portal = portal

    async def search(self, params: dict[str, str]) -> dict:
        return parse_opac_search(await _http_get(f"{OPAC}/ctlsrh.do?{urllib.parse.urlencode(params)}"))

    async def detail(self, bibid: str) -> dict:
        data = parse_opac_detail(await _http_get(f"{OPAC}/catdbl.do?pkey={urllib.parse.quote(bibid)}&locale=ja"))
        if data is None:
            raise PortalError(f"書誌 {bibid} が見つかりません。search_library の bibid(BB で始まる番号)を渡してください。")
        return data

    async def _login(self, reuse: bool = False) -> Page:
        """OPAC に統合認証でログインした状態にする。利用者サービスを開くとSSOを経由して戻ってくる。
        reuse=True なら、開いたままの OPAC の画面がログイン済みに見えればそのまま使う。ただしサーバー側のセッションが
        切れていても画面はログイン済みのまま残るので、使う側で結果を確かめ、だめなら reuse=False でやり直すこと。"""
        page = await self.portal._start()
        if reuse and await self._looks_logged_in(page):
            return page
        for attempt in range(2):
            # 遷移が失敗・中断したときに、残っている前の画面のログイン表示を成功と見誤らないよう、前の画面に印を付ける
            try:
                await page.evaluate("() => { window.__kuportOldPage = true; }")
            except Exception:
                pass
            try:
                await page.goto(ASK_MENU, wait_until="domcontentloaded")
            except Exception:
                # OPAC の即座のリダイレクト(ufisnd.do 等)で goto が中断されることがあるので、下のループで遷移完了を待つ
                pass
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30
            while loop.time() < deadline:
                try:
                    # ログイン済みなら画面上部に利用者名(#useInfoLink)とログアウト(opacLogoff)が出る
                    if OPAC_HOST in page.url and await page.locator(
                        ".loginArea #useInfoLink, .loginArea [onclick*='opacLogoff']"
                    ).count() and not await page.evaluate("() => !!window.__kuportOldPage"):
                        return page
                    if "secioss" in page.url and await page.locator(
                        "#username_input:visible, input[type='password']:visible"
                    ).count():
                        break
                except Exception:
                    pass  # SSO の転送中は画面を読めないことがあるので、次の確認まで待つ
                await asyncio.sleep(0.1)
            if attempt == 0:
                await self.portal._goto_top(for_menu=True, force=True)  # Ku-Port 経由で統合認証にログインしてからやり直す
        raise LoginRequired("図書館(工手の泉)に統合認証でログインできませんでした。" + manual_login_instructions())

    @staticmethod
    async def _looks_logged_in(page: Page) -> bool:
        """開いたままの OPAC の画面がログイン済みに見えるか(画面だけで判断。サーバー側のセッションは確かめない)。"""
        try:
            return OPAC_HOST in page.url and bool(await page.locator("#head_askform").count()) and bool(
                await page.locator(".loginArea #useInfoLink, .loginArea [onclick*='opacLogoff']").count())
        except Exception:
            return False

    async def _nav(self, page: Page, action) -> str:
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS):
            await action()
        return await self.portal._content(page)

    async def _usage_html(self) -> str:
        # まず開いたままの OPAC の画面を使い、読めなければ(セッション切れなど)ログインを確かめ直して1回だけやり直す。
        # 開いたままの画面がなければ、はじめからログインを確かめるので、やり直さない
        reusable = await self._looks_logged_in(await self.portal._start())
        for reuse in ((True, False) if reusable else (False,)):
            page = await self._login(reuse=reuse)
            if not await page.locator("#head_askform").count():
                if reuse:
                    continue
                raise PortalError("利用状況のフォームが見つかりません。OPAC の画面構成が変わった可能性があります。")
            try:
                # 本来は別ウィンドウで開くフォームなので、同じタブに送り直す
                html = await self._nav(page, lambda: page.evaluate(
                    "() => { const f = document.querySelector('#head_askform'); f.target = '_self'; f.submit(); }"
                ))
            except Exception:
                if reuse:
                    continue
                raise
            if "利用状況一覧" in html:
                return html
            if not reuse:
                raise PortalError("利用状況一覧を開けませんでした。" + _opac_message(html))
        raise PortalError("利用状況一覧を開けませんでした。")

    async def usage(self) -> dict:
        async def op():
            return parse_usage(await self._usage_html())
        return await self.portal._run(op)

    async def loan_history(self) -> dict:
        """貸出履歴一覧(利用状況一覧の「貸出履歴一覧へ」)。"""
        async def op():
            await self._usage_html()
            page = self.portal._page
            button = page.locator("button[onclick*='hislst.do']")
            if not await button.count():
                return {"total": 0, "items": [], "message": "貸出履歴はありません。"}
            data = parse_loan_history(await self._nav(page, lambda: button.first.click()))
            if data["total"] > len(data["items"]):
                # 1ページの件数(既定10件)をいちばん多い選択肢にして表示し直す
                select = page.locator(r"select:has(option:text-matches('^\s*\d+件\s*$'))").last
                options = await select.evaluate("s => [...s.options].map(o => [o.value, o.textContent.trim()])") if await select.count() else []
                biggest = max(options, key=lambda o: int(re.sub(r"\D", "", o[1]) or 0), default=None)
                if biggest:
                    try:
                        data = parse_loan_history(await self._nav(page, lambda: select.select_option(biggest[0])))
                    except Exception:
                        pass
                if data["total"] > len(data["items"]):
                    data["message"] = f"全{data['total']}件のうち{len(data['items'])}件だけ表示しています。"
            return data
        return await self.portal._run(op)

    async def search_other(self, params: dict[str, str]) -> dict:
        """他大学の蔵書(NII の CiNii Books)の検索。結果の形は蔵書検索と同じ。"""
        return parse_opac_search(await _http_get(f"{OPAC}/ctnsrh.do?tab_num=2&{urllib.parse.urlencode(params)}"))

    async def search_articles(self, keyword: str) -> dict:
        """論文・外部データベース(NDL サーチ・CiNii など)の横断検索。"""
        query = urllib.parse.urlencode({"site": "all", "search_mode": "simple", "cattp": "", "tab_num": "1", "keywd": keyword})
        return parse_articles(await _http_get(f"{OPAC}/sctabsrh.do?{query}"))

    async def new_arrivals(self) -> list[dict]:
        return parse_title_rows(await _http_get(f"{OPAC}/newexe.do"))

    async def ranking(self) -> list[dict]:
        return parse_title_rows(await _http_get(f"{OPAC}/besexe.do"))

    async def request_hold(self, bibid: str, holding_no: str | None, pickup: str, phone: str,
                           note: str, commit: bool) -> dict:
        """資料の予約依頼。commit=False なら依頼内容確認画面まで進んで内容を返すだけ(申込の確定はしない)。
        holding_no は所蔵の No.(省略時は最初の所蔵)。確認段階で決まった No. を _pinned で返すので、確定時はそれを渡す。"""
        progress = {"sent": False}

        async def op():
            before = _reservation_count(parse_usage(await self._usage_html())) if commit else None
            page = await self._login()
            html = await self._nav(page, lambda: page.goto(
                f"{OPAC}/catdbl.do?pkey={urllib.parse.quote(bibid)}&locale=ja", wait_until="domcontentloaded"))
            detail = parse_opac_detail(html)
            if detail is None:
                raise PortalError(f"書誌 {bibid} が見つかりません。")
            holdings = [h for h in detail["holdings"] if h["_holid"] and h["no"]]
            if not holdings:
                raise PortalError("この資料には予約できる所蔵がありません(電子ブックなど)。")
            if holding_no:
                want = holding_no.strip()
                target = next((h for h in holdings if h["no"] == want or (
                    want.isdigit() and h["no"].isdigit() and int(h["no"]) == int(want))), None)
                if target is None:
                    raise PortalError(f"所蔵 No.{want} はありません。所蔵: {', '.join(h['no'] for h in holdings)}")
            else:
                target = holdings[0]
            if not await page.locator("form[name='svcrsvformcatdbl']").count():
                raise PortalError("この資料の画面に予約ボタンがありません(予約できない資料の可能性があります)。")
            # 予約ボタンと同じ値を入れて、予約依頼(依頼条件の選択)を同じタブで開く
            html = await self._nav(page, lambda: page.evaluate(
                """([holid]) => {
                    const f = document.svcrsvformcatdbl, b = document.getElementById('orderRSV_Formcatdbl');
                    f.action = '/webopac/rsvexm.do'; f.target = '_self'; f.method = 'post';
                    f.holid.value = holid; f.reqType.value = '_NEW';
                    f.bibbr.value = b.bibbr.value; f.bibid.value = b.bibid.value; f.cattp.value = b.cattp.value;
                    f.submit();
                }""", [target["_holid"]]))
            if not await page.locator("select[name=hopar]").count():
                raise PortalError("予約依頼の画面に進めませんでした。" + _opac_message(html))
            await page.select_option("select[name=hopar]", label=pickup)
            html = await self._nav(page, lambda: page.locator("[onclick*='rsvslc.do']").first.click())
            if not await page.locator("[name=wk_tel_inp]").count():
                raise PortalError("依頼情報の入力画面に進めませんでした。" + _opac_message(html))
            kinds = await page.evaluate(
                "() => [...document.querySelectorAll('input[name=rsvType]')].map(r => ({value: r.value, checked: r.checked}))")
            await page.fill("[name=wk_tel_inp]", phone)
            if note:
                await page.fill("[name=note]", note)
            html = await self._nav(page, lambda: page.locator("a:has(img[alt='申込'])").first.click())
            if "依頼内容確認" not in html or await page.locator("[name=wk_tel_inp]:visible").count():
                raise PortalError("依頼内容の確認画面に進めませんでした。" + _opac_message(html))
            info = {"bibid": bibid, "title": detail["title"],
                    "holding": {k: v for k, v in target.items() if not k.startswith("_")},
                    "pickup": pickup, "request_type": next((k["value"] for k in kinds if k["checked"]), None)}
            if not commit:
                return {"status": "preview", "request": info, "confirm_page": _opac_main_text(html, "依頼内容確認"),
                        "_pinned": target["no"]}

            # 依頼内容確認画面の「決定」ボタン(rsvexe.do に送信)。戻るボタンは rsvslc/rsvexm に送る
            final = page.locator("a[onclick*='rsvexe.do']:has(img[alt='決定'])")
            if await final.count() != 1:
                raise PortalError("確認画面の決定ボタンを特定できなかったため、申込を中止しました。サイトから操作してください。")
            progress["sent"] = True
            done = None
            try:
                done = await self._nav(page, lambda: final.first.click())
            except Exception:
                pass  # 結果は利用状況で確かめる(再送はしない)
            result_text = _opac_main_text(done, "依頼") if done else None
            try:
                after = _reservation_count(parse_usage(await self._usage_html()))
            except Exception as e:
                after, error = None, e
            else:
                error = None
            if before is not None and after is not None and after > before:
                return {"status": "requested", "request": info, "result_page": result_text,
                        "reservations": {"before": before, "after": after}}
            return {
                "status": "sent_unverified", "request": info, "result_page": result_text,
                "reservations": {"before": before, "after": after},
                "message": "決定ボタンは押しましたが、利用状況の予約件数が増えたことを確認できませんでした"
                           + (f"(照会のエラー: {type(error).__name__})" if error else "")
                           + "。申込が完了している可能性があるので、やり直さずに get_library_status で確認してください。",
            }
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))


    async def request_external(self, kind: str, fields: dict[str, str], pickup: str, phone: str, note: str,
                               color: bool, source: str, commit: bool) -> dict:
        """学外への依頼(取り寄せ=貸借・文献複写・購入依頼)。commit=False なら依頼内容確認画面まで進めて内容を返すだけ。"""
        spec = EXTERNAL[kind]
        progress = {"sent": False}

        async def op():
            before = _request_count(parse_usage(await self._usage_html()), spec["section"]) if commit else None
            page = await self._login()
            await page.goto(f"{OPAC}/cattab.do?svcaction={spec['action']}", wait_until="domcontentloaded")
            await self.portal._settle(page, 8_000)
            # フォームは name ではなく id で付いているので、document.forms[...](名前・id のどちらでも引ける)で確かめる
            found = False
            for _ in range(30):
                if await page.evaluate("(n) => !!document.forms[n]", spec["form"]):
                    found = True
                    break
                await asyncio.sleep(0.5)
            if not found:
                raise PortalError(f"{kind}の画面を開けませんでした。OPAC の画面構成が変わった可能性があります。")
            await self._nav(page, lambda: page.evaluate(
                "(n) => { const f = document.forms[n]; f.target = '_self'; f.submit(); }", spec["form"]))
            # 依頼条件選択: 複写は複写元(図書 B / 雑誌 S)を選ぶ。ほかは選択肢が1つなので既定のまま →「次へ」
            if kind == "複写":
                code = "B" if source == "図書" else "S"
                kind_radio = page.locator(f"input[type=radio][name=bsflg][value='{code}']")
                if not await kind_radio.count():
                    raise PortalError(f"複写元「{source}」を選べません。")
                await kind_radio.first.check()
            html = await self._nav(page, lambda: page.locator("button:has(img[alt='次へ']), a:has(img[alt='次へ'])").first.click())
            if not await page.locator("[name=wk_tel_inp]").count():
                raise PortalError(f"{kind}の入力画面に進めませんでした。" + _opac_message(html))
            for name, value in fields.items():
                if value:
                    box = page.locator(f"[name='{name}']")
                    if not await box.count():
                        raise PortalError(f"入力欄 {name} がありません。OPAC の画面構成が変わった可能性があります。")
                    await box.first.fill(value)
            await page.fill("[name=wk_tel_inp]", phone)
            if note:
                if not await page.locator("[name=note]").count():
                    raise PortalError("備考の欄がありません。OPAC の画面構成が変わった可能性があります。")
                await page.locator("[name=note]").first.fill(note)
            radio = page.locator(f"input[type=radio][name={spec['pickup_field']}][value='{CAMPUS_CODES[pickup]}']")
            if not await radio.count():
                raise PortalError(f"受取館「{pickup}」を選べません。")
            await radio.first.check()
            if kind == "複写":
                colcp = page.locator(f"input[type=radio][name=colcp][value='{'10' if color else '20'}']")
                if not await colcp.count():
                    raise PortalError("カラーコピーの選択欄がありません。")
                await colcp.first.check()
            html = await self._nav(page, lambda: page.locator("a:has(img[alt='申込']), button:has(img[alt='申込'])").first.click())
            if "依頼内容確認" not in html or await page.locator("[name=wk_tel_inp]:visible").count():
                # 入力画面に戻された = 必須項目の不足など
                raise PortalError(f"{kind}の確認画面に進めませんでした。必須項目を確かめてください。" + _page_error(html))
            info = {"kind": kind, "pickup": pickup, **{k: v for k, v in fields.items() if v}, "note": note,
                    **({"color": color, "source": source} if kind == "複写" else {})}
            if not commit:
                return {"status": "preview", "request": info, "confirm_page": _opac_main_text(html, "依頼内容確認")}

            # 確認画面の「決定」。画面の上下に同じボタンがあることがあるので、送り先がすべて同じなら最初のものを押す
            final = page.locator("a:has(img[alt='決定']), button:has(img[alt='決定'])")
            targets = set()
            for i in range(await final.count()):
                onclick = await final.nth(i).get_attribute("onclick") or ""
                m = re.search(r"/webopac/(\w+)\.do", onclick)
                targets.add(m.group(1) if m else onclick)
            # 送り先は「…exe.do」(予約依頼の決定は rsvexe.do)。送り先が分からないボタンは押さない
            if len(targets) != 1 or not all(re.fullmatch(r"\w+exe", t or "") for t in targets):
                raise PortalError("確認画面の決定ボタンを特定できなかったため、申込を中止しました。サイトから操作してください。")
            progress["sent"] = True
            done = None
            try:
                done = await self._nav(page, lambda: final.first.click())
            except Exception:
                pass  # 結果は利用状況で確かめる(再送はしない)
            result_text = _opac_main_text(done, "依頼") if done else None
            error = None
            try:
                after = _request_count(parse_usage(await self._usage_html()), spec["section"])
            except Exception as e:
                after, error = None, e
            if before is not None and after is not None and after > before:
                return {"status": "requested", "request": info, "result_page": result_text,
                        "count": {"before": before, "after": after}}
            return {
                "status": "sent_unverified", "request": info, "result_page": result_text,
                "count": {"before": before, "after": after},
                "message": "決定ボタンは押しましたが、利用状況の依頼件数が増えたことを確認できませんでした"
                           + (f"(照会のエラー: {type(error).__name__})" if error else "")
                           + "。申込が完了している可能性があるので、やり直さずに get_library_status で確認してください。",
            }
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))


# 学外への依頼の種類ごとの画面(フォーム名・受取館の欄・利用状況の見出し)
EXTERNAL = {
    "取り寄せ": {"action": "orderILN", "form": "head_illform", "pickup_field": "reqar", "section": "貸借依頼"},
    "複写": {"action": "orderICP", "form": "head_illform", "pickup_field": "reqar", "section": "複写依頼"},
    "購入": {"action": "orderODR", "form": "head_odrform", "pickup_field": "odrar", "section": "購入依頼"},
}


def _request_count(usage: dict, section: str) -> int | None:
    """利用状況の「〇〇依頼をしている資料 N件」の N。"""
    for sec in usage["sections"]:
        if sec["name"] == section:
            for line in sec["lines"]:
                m = re.search(r"している資料\s*(\d+)\s*件", line)
                if m:
                    return int(m.group(1))
    return None


def _page_error(html: str) -> str:
    """入力画面に出たエラーの文(赤字など)。"""
    soup = _soup(html)
    texts = [t for t in (_text(n) for n in soup.select(
        ".opac_error, .error, .err, font[color], span[style*='red'], span[style*='#f00'], span[style*='#ff0000']"
    )) if len(t) > 3 and not re.fullmatch(r"[*※（）()必須\s]+", t)]
    return f"(画面のメッセージ: {' / '.join(texts)[:200]})" if texts else _opac_message(html)

def _reservation_count(usage: dict) -> int | None:
    """利用状況の「予約をしている資料 N件」の N。"""
    for section in usage["sections"]:
        if section["name"] == "予約":
            for line in section["lines"]:
                m = re.search(r"予約をしている資料\s*(\d+)\s*件", line)
                if m:
                    return int(m.group(1))
    return None


def _opac_main_text(html: str | None, start: str = "") -> str:
    """OPAC 画面の本文。start があれば、その語が最初に出る所から(上部のメニューで文字数を使わないため)。"""
    if not html:
        return ""
    soup = _soup(html)
    text = _text(soup.body)
    if start and start in text:
        text = text[text.index(start):]
    # 個人のメールアドレスは返さない
    text = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "(登録メールアドレス)", text)
    return text[:1500]


def _opac_message(html: str) -> str:
    m = re.search(r"(OP-\d+-\w)\s*(.{0,80})", _text(_soup(html).body))
    return f"(OPAC のメッセージ: {m.group(1)} {m.group(2)})" if m else ""
