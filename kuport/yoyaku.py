"""シャトルバス予約・学習支援センター予約(yoyaku.sc.kogakuin.ac.jp)の操作と解析。

- どちらも普通の HTML フォーム(CGI)で、統合認証(SECIOSS)の SAML でログインする。Ku-Port と同じブラウザを使い、
  Portal.open_sso で入る(SECIOSS が未ログインなら Ku-Port 経由で自動ログインする)。
- 画面の操作(Reservations)と HTML の解析(parse_*)をこのファイルにまとめている。
- 予約・取消の確定は Portal._run_once で実行し、失敗しても自動で再送しない。確定後の成否は予約照会で確かめる。
"""

from __future__ import annotations

import asyncio
import re
from datetime import date as Date, datetime, timedelta, timezone

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Page

from .portal import NAV_TIMEOUT_MS, Portal, PortalError

JST = timezone(timedelta(hours=9))
HOST = "yoyaku.sc.kogakuin.ac.jp"
BUS_URL = f"https://{HOST}/shuttle_bus/"
BUS_MYPAGE = f"https://{HOST}/shuttle_bus/mypage/"
LSC_URL = f"https://{HOST}/booking/"
LSC_LIST = f"https://{HOST}/booking/?c=booking-list"

BUS_DEADLINE_MIN = 30  # 予約・取消は出発30分前まで(サイトの注意書き)
LSC_CANCEL_HOURS = 24  # 学習支援の取消は受講24時間前まで(予約照会の注意書き)
LSC_MAX_WEEKS = 5  # 学習支援の空き枠を何週先まで見るか
LSC_METHODS = ("対面", "遠隔")
LSC_NOTE_MAX = 400
# 学習支援の予約照会の1件分と、その中のキャンセルボタン(予約がある画面は未確認。バスの予約照会と同じ作りを想定)
LSC_ITEM_SELECTOR = ".reserve-box__item"
LSC_CANCEL_SELECTOR = "a.btn_cancel, a[onclick*='cancel'], a[onclick*='delcheck']"


def now_jst() -> datetime:
    """日本時間の現在時刻(タイムゾーンなし)。サイトの時刻はすべて日本時間。"""
    return datetime.now(JST).replace(tzinfo=None)


# ------------------------------------------------------------------ 解析の共通部品


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _clean(value: str | None) -> str:
    return re.sub(r"[\s　]+", " ", value or "").strip()


def _text(node: Tag | None) -> str:
    return _clean(node.get_text(" ")) if node else ""


def _squash(value: str) -> str:
    # 名前の比較用に空白(全角含む)をすべて除く
    return re.sub(r"[\s　]+", "", value or "")


def norm_route(text: str) -> str:
    """「八王子=>新宿」「八王子→新宿」「八王子 -> 新宿」などを「八王子→新宿」にそろえる。"""
    return re.sub(r"(=>|->|=&gt;|⇒|＞|>|～|~)", "→", _squash(text))


def norm_time(text: str) -> str | None:
    """「8:40」「08:40」「８：４０」を「08:40」にする。時刻でなければ None。"""
    t = (text or "").strip().translate(str.maketrans("０１２３４５６７８９：", "0123456789:"))
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def parse_jp_date(text: str) -> Date | None:
    """「2026年12月07日（月）」「2026年12月8日」から日付を取り出す。"""
    m = re.search(r"(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日", text or "")
    return Date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _pairs(node: Tag | None) -> dict[str, str]:
    """dl の dt/dd と、表の th/td を「見出し → 値」にする。"""
    result: dict[str, str] = {}
    if node is None:
        return result
    for dt in node.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd is not None:
            result.setdefault(_text(dt), _text(dd))
    for tr in node.find_all("tr"):
        for th, td in zip(tr.find_all("th"), tr.find_all("td")):
            result.setdefault(_text(th), _text(td))
    return result


def _errors(soup: BeautifulSoup) -> list[str]:
    nodes = soup.select(".search-box__error, .error, .error-message, .message-box__error, p.error")
    return [t for t in (_text(n) for n in nodes) if t]


# ------------------------------------------------------------------ シャトルバスの解析


def parse_bus_services(html: str) -> dict:
    """便選択画面(bus_booking-2)。便ごとの便名・乗車地・発車時刻・残席と、選ぶときの値(service_id)。"""
    soup = _soup(html)
    dds = soup.select(".select_bus_conf dl.databox dd")
    services = []
    for li in soup.select("ul.select_radio li"):
        radio = li.select_one("input[type=radio]")
        spans = [_text(s) for s in li.select("span")]
        if radio is None or len(spans) < 4:
            continue
        seats_text = spans[3]
        seats = int(seats_text) if seats_text.isdigit() else None
        services.append({
            "name": spans[0],
            "stop": spans[1],
            "time": norm_time(spans[2]) or spans[2],
            "seats": seats if seats is not None else seats_text,
            "available": not radio.has_attr("disabled") and (seats is None or seats > 0),
            "service_id": radio.get("value"),
        })
    return {
        "route": norm_route(_text(dds[0])) if dds else None,
        "date": (d.isoformat() if (d := parse_jp_date(_text(dds[1]) if len(dds) > 1 else "")) else None),
        "services": services,
        "errors": _errors(soup),
    }


def parse_bus_confirm(html: str) -> dict | None:
    """最終確認画面(bus_booking-3)。確認画面でなければ None。"""
    soup = _soup(html)
    if "最終確認" not in soup.get_text() or not soup.select_one("button[name='.send']"):
        return None
    pairs = _pairs(soup.select_one("dl.conf-table"))
    return {
        "route": norm_route(pairs.get("行先", "")),
        "date": (d.isoformat() if (d := parse_jp_date(pairs.get("乗車日", ""))) else None),
        "service": pairs.get("便名"),
        "commuter_pass": pairs.get("定期券"),
    }


def parse_bus_done(html: str) -> str | None:
    """予約完了画面から予約番号を取り出す。"""
    m = re.search(r"予約番号[：:]\s*([0-9A-Za-z\-]+)", _soup(html).get_text())
    return m.group(1) if m else None


def parse_bus_bookings(html: str) -> list[dict]:
    """予約照会(予約履歴一覧)。予約中とキャンセル済みの両方を返す(cancelled で区別)。"""
    soup = _soup(html)
    items = []
    for item in soup.select(".reserve-box__item[data-pk]"):
        pairs = _pairs(item)
        service = pairs.get("便名", "")
        times = re.findall(r"\d{1,2}:\d{2}", service)
        day = parse_jp_date(pairs.get("乗車日", "") or item.get("data-sw_depart", ""))
        items.append({
            "reservation_number": _text(item.select_one(".reserve-box__nunber dd, .reserve-box__number dd")),
            "status": _text(item.select_one(".reserve-box__status")),
            "cancelled": item.get("data-cancel") == "1",
            "route": norm_route(pairs.get("行先", "")),
            "date": day.isoformat() if day else None,
            "time": norm_time(times[-1]) if times else None,
            "service": service,
            "booked_on": pairs.get("予約日"),
            "commuter_pass": pairs.get("定期券"),
            "cancelable": item.select_one("a[onclick*='delcheck']") is not None,
            "_pk": item.get("data-pk"),
        })
    return items


# ------------------------------------------------------------------ 学習支援センターの解析


def parse_lsc_calendar(html: str) -> dict:
    """受講日時選択(booking-2)の週カレンダー。日ごとに時間枠と状態(予約可/予約不可/お休み)を返す。
    _boxes は (日付, 時刻) → 枠ボタンの値(data-box_data)で、予約操作に使う。"""
    soup = _soup(html)
    month = re.search(r"(\d{4})年\s*(\d{1,2})月", _text(soup.select_one(".calendar-box__controllers .month")))
    heads = []
    for th in soup.select("thead.calendar-table__head th"):
        m = re.match(r"(\d{1,2})\s*(\S)?", _text(th))
        if m:
            heads.append((int(m.group(1)), m.group(2) or ""))
    # 列の日付。見出しは「日」だけなので、表示月から順に数え、日が戻ったら翌月にする
    dates: list[Date | None] = []
    if month:
        year, mon, prev = int(month.group(1)), int(month.group(2)), 0
        for day, _ in heads:
            if day < prev:
                mon += 1
                if mon > 12:
                    year, mon = year + 1, 1
            prev = day
            try:
                dates.append(Date(year, mon, day))
            except ValueError:
                dates.append(None)
    else:
        dates = [None] * len(heads)

    rows = []
    for tr in soup.select("tbody.calendar-table__body tr"):
        th = tr.find("th")
        time = norm_time(_text(th))
        if time:
            rows.append((time, tr.find_all("td")))
    # ボタンの値(YYYY-MM-DD-n)に日付が入っているので、あればそちらを優先する
    for _, cells in rows:
        for i, td in enumerate(cells):
            btn = td.select_one("button[data-box_data]")
            if btn and i < len(dates):
                m = re.match(r"(\d{4})-(\d{2})-(\d{2})", btn["data-box_data"])
                if m:
                    dates[i] = Date(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    days = []
    boxes: dict[tuple[str, str], str] = {}
    for i, (day, weekday) in enumerate(heads):
        d = dates[i] if i < len(dates) else None
        slots = []
        for time, cells in rows:
            if i >= len(cells):
                continue
            td = cells[i]
            btn = td.select_one("button[data-box_data]")
            mark = _text(td)
            if btn:
                status = "予約可"
                if d:
                    boxes[(d.isoformat(), time)] = btn["data-box_data"]
            elif "×" in mark:
                status = "予約不可"
            elif mark in ("-", "－", "ー", ""):
                status = "お休み"
            else:
                status = mark
            slots.append({"time": time, "status": status})
        days.append({"date": d.isoformat() if d else None, "weekday": weekday, "slots": slots})
    nxt = soup.select_one("a._next[data-sk], ._next[data-sk]")
    return {"days": days, "next_sk": nxt.get("data-sk") if nxt else None, "_boxes": boxes}


def parse_lsc_teachers(html: str) -> list[dict]:
    """教員選択(booking-3)。available=False は予約済み。"""
    soup = _soup(html)
    return [
        {
            "name": _text(b),
            "available": "_active" in (b.get("class") or []) and not b.has_attr("disabled"),
            "_pk": b.get("data-admin_user_pk"),
        }
        for b in soup.select("button.teacher-box__button")
    ]


def parse_lsc_confirm(html: str) -> dict | None:
    """予約内容の確認・入力画面(booking-4)。確認画面でなければ None。学籍番号は返さない。"""
    soup = _soup(html)
    form = soup.select_one("form")
    if form is None or not soup.select_one("textarea#note"):
        return None
    pairs = _pairs(soup.select_one("dl.conf-box__table"))
    when = pairs.get("受講日時", "")
    times = re.findall(r"\d{1,2}:\d{2}", when)
    day = parse_jp_date(when)
    return {
        "campus": pairs.get("キャンパス"),
        "subject": pairs.get("科目"),
        "teacher": pairs.get("教員"),
        "date": day.isoformat() if day else None,
        "start": norm_time(times[0]) if times else None,
        "end": norm_time(times[1]) if len(times) > 1 else None,
        "students_options": [_text(o) for o in soup.select("#student_num option")],
        "method_options": [_text(o) for o in soup.select("#type option")],
    }


def parse_lsc_bookings(html: str) -> list[dict]:
    """学習支援の予約照会。予約がある状態の画面はまだ見ていないので、項目は見出しと値をそのまま返す。"""
    soup = _soup(html)
    items = []
    for index, item in enumerate(soup.select(LSC_ITEM_SELECTOR)):
        pairs = _pairs(item)
        text = _text(item)
        # 受講日時を表す項目を使う(「予約日」「申込日」は受講日時ではない)
        when = next((v for k, v in pairs.items() if "受講" in k or "日時" in k), None) or next(
            (v for k, v in pairs.items() if "日" in k and not re.search(r"予約日|申込|登録|キャンセル", k)), None
        ) or text
        day = parse_jp_date(when)
        times = re.findall(r"\d{1,2}:\d{2}", when)
        status = _text(item.select_one("[class*='status']"))
        items.append({
            "date": day.isoformat() if day else None,
            "start": norm_time(times[0]) if times else None,
            "status": status or None,
            # バスの予約照会と同じ作りなら data-cancel="1" がキャンセル済み
            "cancelled": item.get("data-cancel") == "1" or "キャンセル" in status,
            "cancelable": len(item.select(LSC_CANCEL_SELECTOR)) == 1,
            "fields": pairs,
            "text": text[:400],
            "_index": index,
        })
    return items


# ------------------------------------------------------------------ 画面操作


def _sent_unverified(list_tool: str, error: Exception | None, action: str = "予約", **extra) -> dict:
    """確定ボタンは押したが、照会で結果を確認できなかったときの返答。再送させないことを明示する。"""
    return {
        "status": "sent_unverified",
        **{k: v for k, v in extra.items() if v is not None},
        "message": (
            f"{action}の確定ボタンは押しましたが、照会で結果を確認できませんでした"
            + (f"(照会のエラー: {type(error).__name__}: {str(error)[:200]})" if error else "")
            + f"。{action}が完了している可能性があるので、同じ操作をやり直さず、先に {list_tool} で確認してください。"
        ),
    }


class Reservations:
    def __init__(self, portal: Portal) -> None:
        self.portal = portal

    async def _open(self, url: str) -> Page:
        return await self.portal.open_sso(url, HOST)

    async def _click_nav(self, page: Page, locator) -> str:
        """ボタンを押してフォーム送信し、次の画面が表示されるまで待って HTML を返す。"""
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS):
            await locator.click()
        return await self.portal._content(page)

    async def _click_accepting_dialog(self, page: Page, locator) -> None:
        """確認ダイアログ(confirm)で OK を押す前提のボタンを押す。ダイアログの承認はこの操作の間だけ有効にする
        (残しておくと、後の別の操作で出たダイアログまで承認してしまうため)。結果は呼び出し側が照会で確かめる。"""
        def accept(dialog):
            asyncio.ensure_future(dialog.accept())
        page.on("dialog", accept)
        try:
            await self._click_nav(page, locator)
        except Exception:
            pass
        finally:
            page.remove_listener("dialog", accept)

    # ---------------- シャトルバス

    async def _bus_services_page(self, route: str, day: Date) -> tuple[Page, dict, dict]:
        """行先・乗車日を選んで便選択画面まで進む。受付期間(定期券の有無で3日先/7日先まで)もここで確かめる。"""
        page = await self._open(BUS_URL)
        meta = await page.evaluate(
            """() => ({
                pass: typeof pass_flg === 'undefined' ? null : String(pass_flg),
                options: [...document.querySelectorAll('#departure option')]
                    .filter(o => o.value).map(o => [o.value, o.textContent.trim()]),
            })"""
        )
        routes = {norm_route(t): v for v, t in meta["options"]}
        if route not in routes:
            raise PortalError(f"行先「{route}」はありません。選べる行先: {', '.join(routes) or '(なし)'}")
        today = now_jst().date()
        days = 7 if meta["pass"] == "1" else 3
        meta["window"] = {"from": today.isoformat(), "to": (today + timedelta(days=days)).isoformat(),
                          "commuter_pass": meta["pass"] == "1"}
        if not today <= day <= today + timedelta(days=days):
            raise PortalError(
                f"{day.isoformat()} の便は予約・照会できません。受付は {meta['window']['from']}〜{meta['window']['to']} の出発便です"
                f"(定期券{'あり: 7日先まで' if meta['pass'] == '1' else 'なし: 3日先まで'})。"
            )
        await page.select_option("#departure", routes[route])
        await page.evaluate("d => { document.querySelector('#dept_date').value = d; }", day.isoformat())
        html = await self._click_nav(page, page.locator("form button.primary").first)
        data = parse_bus_services(html)
        if not data["services"]:
            raise PortalError("便を取得できませんでした。" + (" / ".join(data["errors"]) or "運行がない日の可能性があります。"))
        return page, data, meta

    async def bus_services(self, route: str, day: Date) -> dict:
        async def op():
            _, data, meta = await self._bus_services_page(route, day)
            return {"route": route, "date": day.isoformat(), "booking_window": meta["window"],
                    "services": [{k: v for k, v in s.items() if k != "service_id"} for s in data["services"]]}
        return await self.portal._run(op)

    async def _read(self, url: str) -> str:
        """予約照会の画面を、ブラウザの画面を動かさずに読む(Ku-Port の画面がそのまま残るので、次の Ku-Port の操作で
        ポータルを読み込み直さずに済む)。統合認証のセッションが切れているなど、照会の画面が返らなければ、
        これまでどおりブラウザで統合認証を通して開く。"""
        page = await self.portal._start()
        try:
            resp = await page.context.request.get(url, timeout=NAV_TIMEOUT_MS)
            if resp.ok and f"//{HOST}/" in resp.url and "Shibboleth.sso" not in resp.url:
                html = await resp.text()
                if "reserve-box" in html:
                    return html
        except Exception:
            pass  # 直接読めなければブラウザで開く
        return await self.portal._content(await self._open(url))

    async def _bus_bookings(self) -> list[dict]:
        return parse_bus_bookings(await self._read(BUS_MYPAGE))

    async def bus_bookings(self) -> list[dict]:
        return await self.portal._run(self._bus_bookings)

    async def bus_book(self, route: str, day: Date, time: str, commit: bool, expected: dict | None = None) -> dict:
        """便を予約する。commit=False なら最終確認画面まで進んで内容を返すだけ(確定ボタンは押さない)。
        expected は確認段階で返した便(_pinned)。確定時は、同じ時刻の別の便ではなく、必ずその便を選ぶ。"""
        progress = {"sent": False}

        async def op():
            if commit and expected is None:
                raise PortalError("確認時の便の情報がありません。")
            # 同じ日の同じ行先は1便しか予約できない
            for b in await self._bus_bookings():
                if not b["cancelled"] and b["date"] == day.isoformat() and b["route"] == route:
                    raise PortalError(
                        f"{day.isoformat()} の {route} はすでに予約があります(予約番号 {b['reservation_number']}、{b['service']})。"
                        "便を変えるときは、先にその予約を取り消してください。"
                    )
            page, data, _ = await self._bus_services_page(route, day)
            same_time = [s for s in data["services"] if s["time"] == time]
            if not same_time:
                times = ", ".join(s["time"] for s in data["services"])
                raise PortalError(f"{day.isoformat()} の {route} に {time} 発の便はありません。発車時刻: {times}")
            if expected is not None:
                same_time = [s for s in same_time if [s["name"], s["stop"]] == expected["service"]]
                if not same_time:
                    raise PortalError(f"確認した便({' / '.join(expected['service'])})がなくなったため、予約を中止しました。")
            # 同じ発車時刻の便が複数あれば、空いている最初の便にする
            service = next((s for s in same_time if s["available"]), None)
            if service is None:
                raise PortalError(f"{time} 発の便は満席か受付終了です(残席: {same_time[0]['seats']})。")
            if len(same_time) > 1:
                others = [s for s in same_time if s is not service and s["available"]]
                if others:
                    raise PortalError(
                        f"{time} 発の便が複数あります({', '.join(s['name'] + '/' + s['stop'] for s in same_time)})。"
                        "どの便か区別できないため、サイトから予約してください。"
                    )
            departure = datetime.combine(day, datetime.strptime(time, "%H:%M").time())
            if departure - now_jst() < timedelta(minutes=BUS_DEADLINE_MIN):
                raise PortalError(f"予約は出発の{BUS_DEADLINE_MIN}分前までです({time} 発は受付を終了しています)。")

            radio = page.locator(f"input.m_service_pk1[value='{service['service_id']}']")
            # ラジオボタン本体は非表示なので、それを囲む label を押す
            await page.locator("label", has=radio).first.click()
            html = await self._click_nav(page, page.locator("form button.primary").first)
            confirm = parse_bus_confirm(html)
            if confirm is None:
                errors = _errors(_soup(html))
                raise PortalError("最終確認画面に進めませんでした。" + (" / ".join(errors) or ""))
            confirm_times = [norm_time(t) for t in re.findall(r"\d{1,2}[:：]\d{2}", confirm["service"] or "")]
            if confirm["date"] != day.isoformat() or confirm["route"] != route or time not in confirm_times:
                raise PortalError(f"確認画面の内容が指定と違うため中止しました: {confirm}")
            preview = {**confirm, "time": time, "seats_left": service["seats"]}
            if not commit:
                return {"status": "preview", "booking": preview,
                        "_pinned": {"service": [service["name"], service["stop"]], "confirm": confirm}}
            if confirm != expected["confirm"]:
                raise PortalError(f"確認画面の内容が確認したときと違うため、予約を中止しました(今の内容: {confirm['service']})。")

            progress["sent"] = True
            done_html = None
            try:
                done_html = await self._click_nav(page, page.locator("button[name='.send']"))
            except Exception:
                pass  # 送信後の画面を取りこぼしても、下で予約照会を見て判断する(再送はしない)
            number = parse_bus_done(done_html) if done_html else None
            try:
                bookings = await self._bus_bookings()
            except Exception as e:
                return _sent_unverified("list_shuttle_bus_bookings", e, reservation_number=number)
            match = next(
                (b for b in bookings if not b["cancelled"] and b["date"] == day.isoformat()
                 and b["route"] == route and b["time"] == time and (number is None or b["reservation_number"] == number)),
                None,
            )
            if match is None:
                return _sent_unverified("list_shuttle_bus_bookings", None, reservation_number=number)
            return {"status": "booked", "reservation_number": match["reservation_number"],
                    "booking": {k: v for k, v in match.items() if not k.startswith("_")}}
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))

    async def bus_cancel(self, number: str, commit: bool) -> dict:
        progress = {"sent": False}

        async def op():
            if not number.strip():
                raise PortalError("予約番号を指定してください。")
            page = await self._open(BUS_MYPAGE)
            bookings = parse_bus_bookings(await self.portal._content(page))
            target = next((b for b in bookings if b["reservation_number"] and b["reservation_number"] == number.strip()), None)
            if target is None:
                active = ", ".join(b["reservation_number"] for b in bookings if not b["cancelled"]) or "(なし)"
                raise PortalError(f"予約番号 {number} の予約はありません。予約中の予約番号: {active}")
            public = {k: v for k, v in target.items() if not k.startswith("_")}
            if target["cancelled"]:
                raise PortalError(f"予約番号 {number} はすでにキャンセル済みです。")
            if target["date"] and target["time"]:
                departure = datetime.fromisoformat(f"{target['date']}T{target['time']}")
                if departure - now_jst() < timedelta(minutes=BUS_DEADLINE_MIN):
                    raise PortalError(f"キャンセルは出発の{BUS_DEADLINE_MIN}分前までです。")
            if not target["cancelable"]:
                raise PortalError("この予約にはキャンセルボタンがありません(受付終了の可能性があります)。")
            if not commit:
                return {"status": "preview", "booking": public}

            button = page.locator(f".reserve-box__item[data-pk='{target['_pk']}'] a[onclick*='delcheck']")
            if await button.count() != 1:
                raise PortalError("キャンセルボタンを1つに特定できなかったため中止しました。サイトから操作してください。")
            # キャンセルボタンは確認ダイアログ(confirm)で OK を押すと送信される
            progress["sent"] = True
            await self._click_accepting_dialog(page, button)
            try:
                after = next((b for b in await self._bus_bookings() if b["reservation_number"] == number.strip()), None)
            except Exception as e:
                return _sent_unverified("list_shuttle_bus_bookings", e, action="キャンセル")
            if after is None or not after["cancelled"]:
                return _sent_unverified("list_shuttle_bus_bookings", None, action="キャンセル")
            return {"status": "cancelled", "booking": {k: v for k, v in after.items() if not k.startswith("_")}}
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))

    # ---------------- 学習支援センター

    async def _lsc_subject_page(self, subject: str) -> tuple[Page, str, str]:
        """科目を選んで受講日時選択(1週目)まで進む。"""
        page = await self._open(LSC_URL)
        options = await page.evaluate(
            "() => [...document.querySelectorAll('#m_subject_pk option')].filter(o => o.value).map(o => [o.value, o.textContent.trim()])"
        )
        key = _squash(subject)
        found = next(((v, t) for v, t in options if _squash(t) == key), None) or next(
            ((v, t) for v, t in options if key and key in _squash(t)), None
        )
        if found is None:
            raise PortalError(f"科目「{subject}」はありません。選べる科目: {', '.join(t for _, t in options)}")
        await page.select_option("#m_subject_pk", found[0])
        html = await self._click_nav(page, page.locator("form button.primary").first)
        if "calendar-table" not in html:
            raise PortalError("受講日時の画面に進めませんでした。" + " / ".join(_errors(_soup(html))))
        return page, html, found[1]

    async def _lsc_goto_week(self, page: Page, sk: str) -> str:
        """sk 日後から始まる週のカレンダーを、画面ごと表示し直す(右矢印と同じ要求をフォーム送信で行う)。"""
        sid = await page.locator("input[name=sid]").first.input_value()
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS):
            await page.evaluate(
                """([sid, sk]) => {
                    const f = document.createElement('form');
                    f.method = 'post'; f.action = 'index.cgi';
                    for (const [k, v] of [['c', 'booking-2'], ['sid', sid], ['sk', sk]]) {
                        const i = document.createElement('input');
                        i.type = 'hidden'; i.name = k; i.value = v; f.appendChild(i);
                    }
                    document.body.appendChild(f); f.submit();
                }""",
                [sid, sk],
            )
        return await self.portal._content(page)

    async def lsc_slots(self, subject: str, weeks: int) -> dict:
        async def op():
            page, html, name = await self._lsc_subject_page(subject)
            days = []
            for i in range(weeks):
                cal = parse_lsc_calendar(html)
                days += cal["days"]
                if i == weeks - 1 or not cal["next_sk"]:
                    break
                html = await self._lsc_goto_week(page, cal["next_sk"])
            return {"subject": name, "days": days}
        return await self.portal._run(op)

    async def _lsc_find_slot(self, page: Page, html: str, day: Date, time: str) -> str:
        """day・time の枠が出ている週まで進め、その枠のボタンの値を返す。"""
        for _ in range(LSC_MAX_WEEKS):
            cal = parse_lsc_calendar(html)
            box = cal["_boxes"].get((day.isoformat(), time))
            if box:
                return box
            for d in cal["days"]:
                if d["date"] == day.isoformat():
                    slot = next((s for s in d["slots"] if s["time"] == time), None)
                    if slot is None:
                        times = ", ".join(s["time"] for s in d["slots"])
                        raise PortalError(f"{time} 開始の枠はありません。枠の開始時刻: {times}")
                    raise PortalError(f"{day.isoformat()} {time} の枠は「{slot['status']}」で予約できません。")
            dated = [d["date"] for d in cal["days"] if d["date"]]
            if dated and day.isoformat() < min(dated):
                raise PortalError(f"{day.isoformat()} は予約できる期間より前です(表示は {min(dated)} から)。")
            if not cal["next_sk"]:
                break
            html = await self._lsc_goto_week(page, cal["next_sk"])
        raise PortalError(f"{day.isoformat()} の枠は表示されません(予約できるのはおよそ{LSC_MAX_WEEKS}週先までです)。")

    async def _lsc_bookings(self) -> tuple[list[dict], str]:
        html = await self._read(LSC_LIST)
        return parse_lsc_bookings(html), _text(_soup(html).select_one(".reserve-box"))

    async def lsc_bookings(self) -> dict:
        async def op():
            items, text = await self._lsc_bookings()
            public = [{k: v for k, v in b.items() if not k.startswith("_")} for b in items]
            return {"bookings": public, "page_text": text if not items else None}
        return await self.portal._run(op)

    async def _lsc_teacher_page(self, subject: str, day: Date, time: str) -> tuple[Page, str, list[dict]]:
        """科目・日時の枠を押して教員選択画面まで進む。"""
        page, html, name = await self._lsc_subject_page(subject)
        box = await self._lsc_find_slot(page, html, day, time)
        html = await self._click_nav(page, page.locator(f"button[data-box_data='{box}']"))
        teachers = parse_lsc_teachers(html)
        if not teachers:
            raise PortalError("教員選択の画面に進めませんでした。" + " / ".join(_errors(_soup(html))))
        return page, name, teachers

    async def lsc_teachers(self, subject: str, day: Date, time: str) -> dict:
        async def op():
            _, name, teachers = await self._lsc_teacher_page(subject, day, time)
            return {"subject": name, "date": day.isoformat(), "time": time,
                    "teachers": [{"name": t["name"], "available": t["available"]} for t in teachers]}
        return await self.portal._run(op)

    @staticmethod
    def _active_lsc(items: list[dict], day: Date, time: str) -> dict | None:
        return next((b for b in items if b["date"] == day.isoformat() and b["start"] == time and not b["cancelled"]), None)

    async def lsc_book(
        self, subject: str, day: Date, time: str, teacher: str, method: str, question: str,
        students: int, commit: bool, expected: dict | None = None,
    ) -> dict:
        """expected は確認段階の入力画面の内容(_pinned)。確定時にこれと違えば中止する(姓だけの指定で、別の教員にならないように)。"""
        progress = {"sent": False}

        async def op():
            if commit and expected is None:
                raise PortalError("確認時の予約内容の情報がありません。")
            # 同じ日時にすでに予約があれば中止する(確定後の照会で既存の予約を新しい予約と取り違えないためにも)
            items, _ = await self._lsc_bookings()
            if self._active_lsc(items, day, time):
                raise PortalError(f"{day.isoformat()} {time} にはすでに学習支援センターの予約があります。")
            page, name, teachers = await self._lsc_teacher_page(subject, day, time)
            key = _squash(teacher)
            if not key:
                raise PortalError("teacher(教員名)を指定してください。")
            chosen = next((t for t in teachers if _squash(t["name"]) == key), None)
            if chosen is None:
                partial = [t for t in teachers if key in _squash(t["name"])]
                if len(partial) != 1:
                    raise PortalError(
                        f"教員「{teacher}」を1人に特定できません。この枠の教員: {', '.join(t['name'] for t in teachers)}"
                    )
                chosen = partial[0]
            if not chosen["available"]:
                raise PortalError(f"{chosen['name']} 先生のこの枠は予約済みです。")
            html = await self._click_nav(page, page.locator(f"button[data-admin_user_pk='{chosen['_pk']}']"))
            confirm = parse_lsc_confirm(html)
            if confirm is None:
                raise PortalError("予約内容の入力画面に進めませんでした。" + " / ".join(_errors(_soup(html))))
            if (confirm["date"] != day.isoformat() or confirm["start"] != time
                    or _squash(confirm["teacher"] or "") != _squash(chosen["name"])
                    or _squash(confirm["subject"] or "") != _squash(name)):
                raise PortalError(
                    f"入力画面の内容が指定と違うため中止しました: {confirm['subject']} {confirm['teacher']} "
                    f"{confirm['date']} {confirm['start']}"
                )
            if f"{students}名" not in confirm["students_options"]:
                raise PortalError(f"人数は {', '.join(confirm['students_options'])} から選んでください。")
            if method not in confirm["method_options"]:
                raise PortalError(f"指導方法は {', '.join(confirm['method_options'])} から選んでください。")
            shown = {k: v for k, v in confirm.items() if not k.endswith("_options")}
            preview = {**shown, "students": students, "method": method, "question": question}
            if not commit:
                return {"status": "preview", "booking": preview, "_pinned": shown,
                        "notice": "指導スペースの都合で「対面」が選べないことがあります(サイトの注意書き)。"}

            if shown != expected:
                raise PortalError(f"入力画面の内容が確認したときと違うため、予約を中止しました(今の内容: {shown['subject']} {shown['teacher']})。")
            await page.select_option("#student_num", label=f"{students}名")
            await page.select_option("#type", label=method)
            await page.fill("#note", question)
            progress["sent"] = True
            done_html = None
            try:
                done_html = await self._click_nav(page, page.locator("form button.primary").first)
            except Exception:
                pass  # 結果は下の予約照会で確かめる(再送はしない)
            if done_html and parse_lsc_confirm(done_html) is not None:
                # 入力画面に戻された = 入力エラーで予約されていない。照会でも予約がないと確かめられたら、すぐやり直せるようにする
                problem = "予約できませんでした: " + (" / ".join(_errors(_soup(done_html))) or "入力内容を確認してください。")
                try:
                    now, _ = await self._lsc_bookings()
                except Exception:
                    raise PortalError(problem) from None
                progress["sent"] = self._active_lsc(now, day, time) is not None
                raise PortalError(problem)
            done_text = _text(_soup(done_html).select_one("main, .page__inner")) if done_html else ""
            try:
                after, _ = await self._lsc_bookings()
            except Exception as e:
                return {**_sent_unverified("list_learning_support_bookings", e), "booking": preview, "result_page": done_text[:500]}
            if self._active_lsc(after, day, time) is None:
                return {**_sent_unverified("list_learning_support_bookings", None), "booking": preview, "result_page": done_text[:500]}
            return {"status": "booked", "booking": preview, "result_page": done_text[:500]}
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))

    async def lsc_cancel(self, day: Date, time: str, commit: bool, expected: str | None = None) -> dict:
        """expected は確認段階で返した予約の内容(_pinned)。確定時にこれと違えば、別の予約とみなして中止する。"""
        progress = {"sent": False}

        async def op():
            page = await self._open(LSC_LIST)
            items = parse_lsc_bookings(await self.portal._content(page))
            matches = [b for b in items if b["date"] == day.isoformat() and b["start"] == time and not b["cancelled"]]
            if not matches:
                raise PortalError(f"{day.isoformat()} {time} の予約は見つかりません。予約: "
                                  + (", ".join(f"{b['date']} {b['start']}" for b in items if not b["cancelled"]) or "(なし)"))
            if len(matches) > 1:
                raise PortalError("同じ日時の予約が複数あり、取り消す予約を特定できません。サイトから操作してください。")
            target = matches[0]
            public = {k: v for k, v in target.items() if not k.startswith("_")}
            start = datetime.combine(day, datetime.strptime(time, "%H:%M").time())
            if start - now_jst() < timedelta(hours=LSC_CANCEL_HOURS):
                raise PortalError(f"キャンセルは受講の{LSC_CANCEL_HOURS}時間前までです。学習支援センターに直接連絡してください。")
            if not target["cancelable"]:
                raise PortalError("この予約のキャンセルボタンを1つに特定できません(受付終了か、画面の作りが想定と違う可能性があります)。")
            if not commit:
                return {"status": "preview", "booking": public, "_pinned": target["text"]}
            if expected is not None and target["text"] != expected:
                raise PortalError("この日時の予約の内容が確認したときと変わっているため、キャンセルを中止しました。")

            # 解析したときと同じ並びの n 番目の予約の中にある、ただ1つのキャンセルボタンを押す
            item = page.locator(LSC_ITEM_SELECTOR).nth(target["_index"])
            item_text = _clean(await item.inner_text())
            when = parse_jp_date(item_text)
            if when != day or time not in [norm_time(t) for t in re.findall(r"\d{1,2}:\d{2}", item_text)]:
                raise PortalError("画面上の予約と解析結果が一致しないため、キャンセルを中止しました。サイトから操作してください。")
            button = item.locator(LSC_CANCEL_SELECTOR)
            if await button.count() != 1:
                raise PortalError("キャンセルボタンを1つに特定できなかったため中止しました。サイトから操作してください。")
            progress["sent"] = True
            await self._click_accepting_dialog(page, button)
            try:
                after = parse_lsc_bookings(await self.portal._content(await self._open(LSC_LIST)))
            except Exception as e:
                return {**_sent_unverified("list_learning_support_bookings", e, action="キャンセル"), "booking": public}
            cancelled = next((b for b in after if b["date"] == day.isoformat() and b["start"] == time and b["cancelled"]), None)
            if self._active_lsc(after, day, time) is None and cancelled is not None:
                return {"status": "cancelled", "booking": public}
            return {**_sent_unverified("list_learning_support_bookings", None, action="キャンセル"), "booking": public}
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))
