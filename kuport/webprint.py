"""Webプリント(学内のオンデマンド印刷、print.ccs.kogakuin.ac.jp / 富士フイルム ApeosWare Management Suite 2)。

- ログインは独自の画面だが、ID・パスワードは統合認証と同じ(.env の KUPORT_ID / KUPORT_PASSWORD)。
- ファイルを送ると「保留中」のジョブになり、選んだプリンターの前でログインして出力したときに初めて印刷される。
  料金(ポイント)も出力したときに引かれる(送っただけでは減らない)。
- ジョブ一覧(GetTokenPrints)とキャンセル(DeleteTokenPrintJobs)は画面裏の JSON の API を、画面と同じ手順で使う。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from playwright.async_api import Page

from .portal import NAV_TIMEOUT_MS, LoginRequired, NotSent, Portal, PortalError
from .yoyaku import now_jst

BASE = "https://print.ccs.kogakuin.ac.jp"
LOGIN = f"{BASE}/Login"
DASHBOARD = f"{BASE}/User/UserDashboard/"
UPLOAD = f"{BASE}/User/Print/WebPrint/Print"
JOBS = f"{BASE}/User/Print/Admin/PrintJobs?menuFlag=7"
JOBS_API = f"{BASE}/User/Print/Admin/GetTokenPrints?jobType=All&jobStatus=All"
PAGE_LIMIT = 100

MAX_BYTES = 30 * 1024 * 1024  # Webプリントの画面の案内どおり 30MB まで
# よく使われる形式だけ受け付ける(実際に印刷できる形式はサーバー側が判断し、だめなら送信結果で分かる)
EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".txt", ".jpg", ".jpeg", ".png",
              ".tif", ".tiff", ".bmp", ".gif", ".xdw", ".xbd"}
COLORS = {"自動": "#pm_rdAuto", "白黒": "#pm_rdBW", "カラー": "#pm_rdColour"}
DUPLEX = {"片面": "#pm_rdSimplex", "両面(長辺とじ)": "#pm_rdLongEdgeDuplex", "両面(短辺とじ)": "#pm_rdShortEdgeDuplex"}
PAPERS = ("A4", "A3", "A5", "B4", "B5")
# パスワードが違うまま送り続けてアカウントが止められないよう、この秒数の間にこの回数失敗したら、送るのをやめる
LOGIN_FAILURES_MAX = 3
LOGIN_FAILURES_WINDOW_S = 600.0


def _job(fields: list[str], row: list) -> dict:
    data = dict(zip(fields, row))
    cost = data.get("Cost")
    try:
        cost = float(cost)
    except (TypeError, ValueError):
        pass
    canceled = data.get("IsCanceled")
    if isinstance(canceled, str):
        canceled = canceled.strip().lower() == "true"
    try:
        job_id = int(data.get("JobId"))
    except (TypeError, ValueError):
        job_id = data.get("JobId")
    return {
        "job_id": job_id,
        "name": data.get("JobName"),
        "type": data.get("JobType"),
        "status": data.get("JobStatusDescription") or data.get("JobStatus"),
        "holding": data.get("JobStatus") == "Holding",
        "cancelled": bool(canceled),
        "cost_points": cost,
        "created": data.get("CreatedTime"),
        "printer": data.get("PhysicalPrinterName") or None,
    }


def fingerprint_bytes(data: bytes) -> str:
    return f"{len(data)}:{hashlib.sha256(data).hexdigest()}"


def file_fingerprint(path: Path) -> str:
    """確認段階と確定段階で同じファイルかを確かめるための値(大きさと中身のハッシュ)。"""
    return fingerprint_bytes(path.read_bytes())


def check_file(file_path: str) -> Path:
    raw = (file_path or "").strip()
    # ネットワーク上の共有フォルダ(\\server\share)は、接続先に認証情報が送られることがあるので受け付けない
    if raw.startswith(("\\\\", "//")):
        raise PortalError("ネットワーク上のパス(\\\\サーバー\\共有)は使えません。この PC のフォルダにあるファイルを指定してください。")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise PortalError("file_path はフルパス(例: C:\\Users\\...\\資料.pdf、Linux なら /home/…/資料.pdf)で指定してください。")
    path = path.resolve()
    if not path.is_file():
        raise PortalError(f"ファイルが見つかりません: {file_path}(この PC 上のファイルのパスを渡してください)")
    if path.suffix.lower() not in EXTENSIONS:
        raise PortalError(f"{path.suffix or '拡張子なし'} のファイルは送れません。使える形式: {', '.join(sorted(EXTENSIONS))}")
    size = path.stat().st_size
    if size == 0 or size > MAX_BYTES:
        raise PortalError(f"ファイルの大きさが範囲外です({size} バイト。1 バイト〜{MAX_BYTES // 1024 // 1024}MB)。")
    return path


def _same_name(a: str | None, b: str) -> bool:
    import unicodedata

    norm = lambda s: unicodedata.normalize("NFKC", s or "").casefold().strip()
    return norm(a) == norm(b)


def page_count(path: Path) -> int | None:
    if path.suffix.lower() != ".pdf":
        return None
    try:
        from pypdf import PdfReader

        return len(PdfReader(str(path)).pages)
    except Exception:
        return None


def _logged_in_url(url: str) -> bool:
    """ログイン後の画面か(ログイン画面の ReturnUrl=/User/... に引っかからないよう、パスだけで判定する)。"""
    from urllib.parse import urlsplit

    path = urlsplit(url).path.lower()
    return path.startswith("/user/") and "login" not in path


class WebPrint:
    def __init__(self, portal: Portal) -> None:
        self.portal = portal
        self._login_failures: list[float] = []  # ログインに失敗した時刻

    async def _login(self) -> Page:
        page = await self.portal._start()
        await page.goto(DASHBOARD, wait_until="domcontentloaded")
        if _logged_in_url(page.url):
            try:
                await page.wait_for_selector("#balance, #totalSheets", state="attached", timeout=8_000)
            except Exception:
                pass
            return page
        if not (self.portal.user_id and self.portal.password):
            raise LoginRequired("Webプリントにログインするには .env に KUPORT_ID と KUPORT_PASSWORD を設定してください。")
        now = time.monotonic()
        self._login_failures = [t for t in self._login_failures if now - t < LOGIN_FAILURES_WINDOW_S]
        if len(self._login_failures) >= LOGIN_FAILURES_MAX:
            raise LoginRequired(
                f"Webプリントのログインに続けて {LOGIN_FAILURES_MAX} 回失敗したため、しばらく({LOGIN_FAILURES_WINDOW_S / 60:.0f}分ほど)試しません。"
                ".env の KUPORT_ID と KUPORT_PASSWORD を確かめ、直したら MCP クライアントを再起動してください。")
        if "/login" not in page.url.lower():
            await page.goto(LOGIN, wait_until="domcontentloaded")
        await page.fill("#Username", self.portal.user_id)
        await page.fill("#Password", self.portal.password)
        await page.locator("#um-login-submit").click()
        try:
            await page.wait_for_url(_logged_in_url, timeout=20_000)
        except Exception:
            self._login_failures.append(time.monotonic())
            message = ""
            try:
                message = re.sub(r"\s+", " ", await page.locator(".ui-dialog:visible").first.inner_text())[:200]
            except Exception:
                pass
            raise LoginRequired(
                "Webプリントにログインできませんでした" + (f"({message})" if message else "")
                + "。ID・パスワード(統合認証と同じ)を確認してください。"
            ) from None
        self._login_failures.clear()
        try:
            await page.wait_for_selector("#balance, #totalSheets", state="attached", timeout=8_000)
        except Exception:
            pass
        return page

    async def _jobs(self, page: Page) -> list[dict]:
        """プリントジョブ一覧(画面の裏で使われている JSON の API)。ログイン中のページから同じ Cookie で取る。
        ジョブ一覧の画面を開いた状態でないと空の一覧が返るので、先にその画面にいるようにする。"""
        if "PrintJobs" not in page.url:
            await page.goto(JOBS, wait_until="domcontentloaded")
        jobs: list[dict] = []
        offset = 0
        while True:
            data = await page.evaluate(
                """async (url) => {
                    const r = await fetch(url + '&dt=' + Date.now(), {credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'}});
                    return {status: r.status, text: await r.text()};
                }""",
                f"{JOBS_API}&Offset={offset}&Limit={PAGE_LIMIT}",
            )
            try:
                body = json.loads(data["text"]) if data["status"] == 200 else None
            except ValueError:
                body = None
            # エラーの応答を「ジョブなし」と取り違えないよう、形を確かめる
            if not isinstance(body, dict) or not isinstance(body.get("fields"), list) or not isinstance(body.get("items"), list):
                raise PortalError(f"Webプリントのジョブ一覧を読み取れませんでした(HTTP {data['status']})。")
            jobs += [_job(body["fields"], row) for row in body["items"]]
            total = body.get("numberOfAllItems")
            offset += len(body["items"])
            if not body["items"] or not isinstance(total, int) or offset >= total or offset >= 1000:
                return jobs

    async def _dashboard(self, page: Page) -> dict:
        if "/user/userdashboard" not in page.url.lower() or not await page.locator("#balance").count():
            await page.goto(DASHBOARD, wait_until="domcontentloaded")
            try:
                await page.wait_for_selector("#balance, #totalSheets", state="attached", timeout=8_000)
            except Exception:
                pass
        values = await page.evaluate(
            """() => ({
                sheets: document.querySelector('#totalSheets')?.value,
                balance: document.querySelector('#balance')?.value,
            })"""
        )
        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        return {"sheets_this_month": num(values.get("sheets")), "balance_points": num(values.get("balance"))}

    async def _printers(self, page: Page) -> dict[str, str]:
        await page.goto(UPLOAD, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector("#pm_PrintQueue", state="attached", timeout=8_000)
        except Exception:
            pass
        options = await page.evaluate(
            "() => [...document.querySelectorAll('#pm_PrintQueue option')].map(o => [o.value, o.textContent.trim()])"
        )
        return {text: value for value, text in options if value and text}

    async def status(self, include_finished: bool) -> dict:
        async def op():
            page = await self._login()
            info = await self._dashboard(page)
            printers = await self._printers(page)
            jobs = await self._jobs(page)
            if not include_finished:
                jobs = [j for j in jobs if j["holding"] or not (j["cancelled"] or j["status"] in ("プリント完了", "キャンセル"))]
            return {**info, "printers": list(printers), "jobs": jobs}
        return await self.portal._run(op)

    @staticmethod
    def _pick_printer(printers: dict[str, str], campus: str) -> tuple[str, str]:
        matches = [(text, value) for text, value in printers.items() if campus in text]
        if len(matches) != 1:
            raise PortalError(f"「{campus}」のプリンターを1つに決められません。プリンター: {', '.join(printers) or '(なし)'}")
        return matches[0]

    async def submit(self, path: Path, campus: str, copies: int, color: str, duplex: str, paper: str | None,
                     commit: bool, expected: str | None = None) -> dict:
        """Webプリントにファイルを送る。commit=False なら設定を確かめて内容を返すだけ(送らない)。
        commit=True のときは、ファイルを一度だけ読んで expected(確認段階の指紋)と同じか確かめ、その写しを送る
        (確認の後でファイルが書き換えられても、確認した中身だけを送るため)。"""
        progress = {"sent": False}

        async def op():
            page = await self._login()
            printers = await self._printers(page)
            printer_name, printer_value = self._pick_printer(printers, campus)
            info = {"file": path.name, "pages": page_count(path), "printer": printer_name, "copies": copies,
                    "color": color, "duplex": duplex, "paper": paper or "指定なし"}
            if not commit:
                # 確定のときに入れる設定が画面にあるかを、ここで確かめておく
                problem = await page.evaluate(
                    """([colorId, duplexId, paper]) => {
                        for (const sel of ['#pm_PrintQueue', '#pm_PaperSize', '#pm_NoOfCopies', '#pm_btnPrint',
                                           'input[type=file][name=FilePath]', colorId, duplexId]) {
                            if (!document.querySelector(sel)) return sel;
                        }
                        const ok = [...document.querySelectorAll('#pm_PaperSize option')].some(o => o.value === paper);
                        return ok ? null : 'paper:' + paper;
                    }""",
                    [COLORS[color], DUPLEX[duplex], paper or "指定なし"],
                )
                if problem:
                    raise PortalError(f"Webプリントの画面に必要な項目がありません({problem})。画面の作りが変わった可能性があります。")
                dash = await self._dashboard(page)
                return {"status": "preview", "job": info, **dash}

            data = path.read_bytes()
            if expected is not None and fingerprint_bytes(data) != expected:
                raise PortalError("確認した後でファイルの中身が変わったため、送信を中止しました。")
            snapshot_dir = Path(tempfile.mkdtemp(prefix="kuport-webprint-"))
            snapshot = snapshot_dir / path.name
            snapshot.write_bytes(data)
            try:
                return await self._send(page, snapshot, info, printer_value, color, duplex, paper, copies, progress)
            finally:
                shutil.rmtree(snapshot_dir, ignore_errors=True)
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))

    async def _send(self, page: Page, path: Path, info: dict, printer_value: str, color: str, duplex: str,
                    paper: str | None, copies: int, progress: dict) -> dict:
            before = {j["job_id"] for j in await self._jobs(page)}
            started = now_jst() - timedelta(minutes=2)  # サーバーとの時計のずれを見込む
            await page.goto(UPLOAD, wait_until="domcontentloaded")
            await self.portal._settle(page, 8_000)
            await page.set_input_files("input[type=file][name=FilePath]", str(path))
            # 選択欄・ラジオボタンは独自の部品で隠れているので、値を入れて change を送る
            ok = await page.evaluate(
                """([queue, colorId, duplexId, paper, copies]) => {
                    const fire = el => { el.dispatchEvent(new Event('change', {bubbles: true})); if (window.jQuery) jQuery(el).trigger('change'); };
                    const q = document.querySelector('#pm_PrintQueue');
                    if (!q) return 'queue';
                    q.value = queue; fire(q);
                    for (const id of [colorId, duplexId]) { const r = document.querySelector(id); if (!r) return id; r.checked = true; fire(r); }
                    const p = document.querySelector('#pm_PaperSize');
                    if (!p) return 'paper';
                    p.value = paper || '指定なし'; if (p.value !== (paper || '指定なし')) return 'paper';
                    fire(p);
                    const c = document.querySelector('#pm_NoOfCopies'); if (!c) return 'copies'; c.value = String(copies); fire(c);
                    return q.value === queue ? 'ok' : 'queue';
                }""",
                [printer_value, COLORS[color], DUPLEX[duplex], paper or "", copies],
            )
            if ok != "ok":
                raise PortalError(f"印刷の設定を入れられませんでした({ok})。サイトから操作してください。")
            button = page.locator("#pm_btnPrint")
            if not await button.count() or not await button.is_enabled():
                raise PortalError("プリントボタンを押せませんでした。")
            response: dict = {"Success": None}
            clicked = False
            posts: list[str] = []  # ボタンを押した後に出た送信。押す操作がエラーになっても、送れていれば「送っていない」とは言わない

            def on_request(request) -> None:
                if request.method == "POST" and "/WebPrint/" in request.url:
                    posts.append(request.url)

            page.on("request", on_request)
            progress["sent"] = True
            try:
                async with page.expect_response(
                    lambda r: "/WebPrint/Print" in r.url and r.request.method == "POST", timeout=NAV_TIMEOUT_MS * 4
                ) as info_res:
                    await button.click()
                    clicked = True
                body = await (await info_res.value).json()
                response = body if isinstance(body, dict) else {"Success": None}
            except Exception as e:
                await asyncio.sleep(5)  # 大きなファイルの送信が続いている可能性があるので、すぐには画面を離れない
                if not clicked and not posts:
                    progress["sent"] = False
                    raise PortalError(f"プリントボタンを押せませんでした: {type(e).__name__}") from e
                response = {"Success": None, "error": type(e).__name__}
            finally:
                page.remove_listener("request", on_request)
            if response.get("Success") is False and not response.get("instanceID"):
                # サーバーがはっきり断った(ファイル形式・大きさなど)ときだけ失敗とする
                reason = response.get("Message") or response.get("ErrorMessage") or "理由の表示はありません"
                raise NotSent(f"Webプリントに断られたため、ジョブは作られていません: {reason}\n"
                              "直してから、confirm_token なしで呼び直して、確認からやり直してください。")

            def created_after(job: dict) -> bool:
                try:
                    return datetime.strptime(job["created"] or "", "%Y/%m/%d %H:%M:%S") >= started
                except ValueError:
                    return True

            # 送信後の処理(受付)が終わるまで少し待ってから、一覧で新しいジョブを探す(再送はしない)。
            # 送信より前からあったジョブと、送信より前に作られたジョブは除く
            new_jobs: list[dict] = []
            for _ in range(20):
                await asyncio.sleep(1.5)
                try:
                    fresh = [j for j in await self._jobs(page) if j["job_id"] not in before and created_after(j)]
                except PortalError:
                    fresh = []
                # 名前が同じものを優先し、サーバーで名前が変わった場合に備えて、新しいジョブが1つだけならそれとみなす
                new_jobs = [j for j in fresh if _same_name(j["name"], path.name)] or (fresh if len(fresh) == 1 else [])
                if new_jobs and all(j["status"] != "受付処理中" for j in new_jobs):
                    break
            if not new_jobs:
                return {
                    "status": "sent_unverified",
                    "job": info,
                    "message": (response.get("Message") or "")
                    + " プリントボタンは押しましたが、ジョブ一覧で新しいジョブを確認できませんでした。受け付けられている可能性があるので、"
                      "同じファイルを送り直す前に get_webprint_status で確認してください。",
                }
            if any(j["cancelled"] or re.search(r"エラー|失敗|中止", j["status"] or "") for j in new_jobs):
                return {"status": "failed", "job": info, "jobs": new_jobs,
                        "message": "ジョブは作られましたが、エラーかキャンセルになりました。ファイルの形式や中身を確認してください。"}
            if any(j["status"] == "受付処理中" for j in new_jobs):
                return {"status": "processing", "job": info, "jobs": new_jobs,
                        "message": "受付処理中です。少し待ってから get_webprint_status で状態を確認してください(送り直さないこと)。"}
            return {"status": "submitted", "job": info, "jobs": new_jobs,
                    "next_step": f"{info['printer']} の前でログインすると印刷されます(料金はそのとき引かれます)。"}

    async def cancel(self, job_id: int, commit: bool, expected: dict | None = None) -> dict:
        """expected は確認段階のジョブ(名前・作成日時)。確定時にこれと違えば中止する。"""
        progress = {"sent": False}

        async def op():
            page = await self._login()
            await page.goto(JOBS, wait_until="domcontentloaded")
            await self.portal._settle(page, 8_000)
            jobs = await self._jobs(page)
            target = next((j for j in jobs if j["job_id"] == job_id), None)
            if target is None:
                raise PortalError(f"ジョブ {job_id} はありません。get_webprint_status の job_id を使ってください。")
            if not target["holding"]:
                raise PortalError(f"ジョブ {job_id} は「{target['status']}」なので取り消せません(保留中のジョブだけ取り消せます)。")
            if not commit:
                return {"status": "preview", "job": target,
                        "_pinned": {"name": target["name"], "created": target["created"]}}
            if expected is not None and (target["name"], target["created"]) != (expected.get("name"), expected.get("created")):
                raise PortalError("このジョブ番号の内容が確認したときと違うため、取り消しを中止しました。")

            # 画面の行にはジョブ ID(td の uniqueid)があるので、それで行を選ぶ。チェック →「キャンセル」→「はい」
            await self.portal._settle(page, 8_000)
            rows = page.locator(f"tr:has(td[uniqueid='{int(job_id)}'])")
            if await rows.count() != 1:
                raise PortalError("画面の一覧でこのジョブの行を1つに特定できないため、取り消しを中止しました"
                                  "(表示されていない後ろのページにある可能性があります)。サイトから操作してください。")
            row = rows.first
            text = re.sub(r"\s+", " ", await row.inner_text())
            if target["name"] not in text:
                raise PortalError("画面の行とジョブ名が一致しないため、取り消しを中止しました。サイトから操作してください。")
            checked = page.locator("td[uniqueid] input[type=checkbox]:checked")
            if await checked.count():
                raise PortalError("ほかのジョブにチェックが入っているため、取り消しを中止しました。")
            await row.locator("input[type=checkbox]").first.check(force=True)
            if await checked.count() != 1:
                raise PortalError("チェックの付いたジョブが1つではないため、取り消しを中止しました。")
            await page.locator("#pm_printJobDelete").click()
            yes = page.locator(".ui-dialog:visible button", has_text=re.compile(r"^\s*はい\s*$"))
            await yes.first.wait_for(state="visible", timeout=10_000)
            dialog_text = re.sub(r"\s+", " ", await page.locator(".ui-dialog:visible").first.inner_text())
            if target["name"] not in dialog_text:
                raise PortalError("確認画面のジョブ名が違うため、取り消しを中止しました。")
            progress["sent"] = True
            await yes.first.click()
            after = None
            for _ in range(10):
                await asyncio.sleep(1.5)
                try:
                    after = next((j for j in await self._jobs(page) if j["job_id"] == job_id), None)
                except PortalError:
                    continue  # 一時的に読めなくても、取り消しは送ってあるので確認だけやり直す
                if after and after["cancelled"]:
                    return {"status": "cancelled", "job": after}
            return {"status": "sent_unverified", "job": after or target,
                    "message": "キャンセルを送りましたが、一覧ではまだ取り消されていません。get_webprint_status で確認してください。"}
        return await (self.portal._run_commit(op, progress) if commit else self.portal._run(op))
