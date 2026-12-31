"""Google ドライブ・Google ドキュメントの共有リンクから、ファイルの本体を取り出して保存する。

Ku-LMS の資料の多くは、教員の Google ドライブへのリンク(外部資料)になっている。大学の Google アカウント
(工学院 Google Workspace)でログインしたブラウザ(Ku-Port と同じプロファイル)の Cookie を使って取り出す。
- ドライブのファイル(/file/d/ID)… drive.usercontent.google.com/download で本体を取る
- Google ドキュメント・スライド・スプレッドシート … Office 形式(docx/pptx/xlsx)に書き出して取る
- フォルダ(/drive/folders/ID)… embeddedfolderview で中身の一覧を読み、ファイルを1つずつ取る(サブフォルダは2段まで。
  深すぎる・多すぎて取らなかったものは、エラーとして返す)
ログインが切れていたら、アカウント名(メールアドレス)を入れて統合認証(SAML)に進むところまで自動で行う。
"""

from __future__ import annotations

import asyncio
import html as htmlmod
import http.cookiejar
import os
import re
import urllib.error
import urllib.request
import hashlib
from pathlib import Path
from urllib.parse import unquote, urlencode

from bs4 import BeautifulSoup

from playwright.async_api import Page

from .portal import NAV_TIMEOUT_MS, LoginRequired, PortalError, fit_name

FILE_RE = re.compile(
    r"(?:drive\.google\.com/(?:u/\d+/)?(?:file/d/|open\?(?:[^#\s]*&)?id=|uc\?(?:[^#\s]*&)?id=)"
    r"|drive\.usercontent\.google\.com/(?:u/\d+/)?download\?(?:[^#\s]*&)?id=)([\w-]{20,})"
)
FOLDER_RE = re.compile(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([\w-]{20,})")
DOCS_RE = re.compile(r"docs\.google\.com/(document|presentation|spreadsheets|drawings)/(?:u/\d+/)?d/([\w-]{20,})")
EXPORT = {"document": "export?format=docx", "presentation": "export/pptx",
          "spreadsheets": "export?format=xlsx", "drawings": "export/png"}
# Google のログイン画面のメール欄(2026-12 に type が email から text に変わった)
EMAIL_INPUT = "#identifierId:visible, input[type=email]:visible"
FOLDER_DEPTH = 2
FOLDER_MAX_FILES = 100
# これより大きいファイル(講義動画など)は取り出さず、ショートカットを置く(メモリとドライブの容量を食うため)
MAX_FILE_BYTES = int(float(os.getenv("KULMS_MAX_FILE_MB", "300")) * 1024 * 1024)
SIZE_RE = re.compile(r"[（(]\s*([\d.]+)\s*([KMG])\s*[）)]", re.I)


class NotDownloadable(PortalError):
    """オーナーがダウンロードを許可していないファイル。"""


class TooLarge(PortalError):
    """MAX_FILE_BYTES より大きいファイル。"""


def is_drive_url(url: str | None) -> bool:
    return bool(url) and bool(FILE_RE.search(url) or FOLDER_RE.search(url) or DOCS_RE.search(url))


def google_account() -> str:
    """大学の Google アカウント(.env の KULMS_GOOGLE_ACCOUNT)。KUPORT_ID とは別物なので、ここからは作らない。"""
    return os.getenv("KULMS_GOOGLE_ACCOUNT", "").strip()


def safe_name(name: str | None, fallback: str = "download") -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "").strip(" .")
    return fit_name((name or fallback)[:150])


def download_name(disposition: str, fallback: str) -> str:
    """Content-Disposition からファイル名を取り出す(filename* を優先。生の UTF-8/Shift_JIS も読む)。"""
    name = None
    if m := re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", disposition, re.I):
        name = unquote(m.group(1).strip().strip('"'))
    elif m := re.search(r'filename\s*=\s*"?([^";]+)"?', disposition, re.I):
        name = unquote(m.group(1).strip())
        for enc in ("utf-8", "cp932"):  # ヘッダーに生のバイト列で入っている場合
            try:
                name = name.encode("latin-1").decode(enc)
                break
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
    return safe_name(name, safe_name(fallback))


def save_bytes(dest_dir: Path, name: str, body: bytes) -> tuple[Path, bool]:
    """同じ名前・同じ内容なら再利用し、内容が違えば連番で保存する。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    body_hash = hashlib.sha256(body).digest()

    def same_content(path: Path) -> bool:
        if not path.is_file() or path.stat().st_size != len(body):
            return False

        file_hash = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                file_hash.update(chunk)

        return file_hash.digest() == body_hash

    path = dest_dir / name
    i = 2
    while path.exists():
        if same_content(path):
            return path, False

        path = dest_dir / f"{Path(name).stem} ({i}){Path(name).suffix}"
        i += 1

    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(body)
    os.replace(tmp, path)
    return path, True


class Drive:
    """ブラウザのページ(Cookie)を借りて、Google ドライブから取り出す。"""

    def __init__(self, page: Page) -> None:
        self.page = page
        self._login_tried = False
        self._opener: urllib.request.OpenerDirector | None = None

    async def _make_opener(self) -> urllib.request.OpenerDirector:
        """ブラウザの Cookie を写した HTTP クライアント。大きなファイルを Playwright 経由で受けると
        ドライバー(Node.js)がメモリ不足で落ちるので、ダウンロードは Python 側で直接行う。"""
        jar = http.cookiejar.CookieJar()
        for c in await self.page.context.cookies():
            jar.set_cookie(http.cookiejar.Cookie(
                0, c["name"], c["value"], None, False, c["domain"], True, c["domain"].startswith("."),
                c["path"], True, c["secure"], int(c["expires"]) if c.get("expires", -1) > 0 else None,
                c.get("expires", -1) <= 0, None, None, {}))
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        ua = await self.page.evaluate("navigator.userAgent")
        opener.addheaders = [("User-Agent", ua), ("Accept-Language", "ja,en;q=0.8")]
        return opener

    def _fetch(self, url: str) -> tuple[int, bytes, dict, str]:
        try:
            resp = self._opener.open(url, timeout=NAV_TIMEOUT_MS / 1000 * 4)
        except urllib.error.HTTPError as e:
            return e.code, b"", {k.lower(): v for k, v in e.headers.items()}, e.url
        with resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            size = int(headers.get("content-length") or 0)
            if not headers.get("content-type", "").startswith("text/html") and size > MAX_FILE_BYTES:
                raise TooLarge(f"{size / 1024 / 1024:.0f}MB")
            chunks, total = [], 0
            while chunk := resp.read(1 << 20):
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_FILE_BYTES and not headers.get("content-type", "").startswith("text/html"):
                    raise TooLarge(f"{total / 1024 / 1024:.0f}MB 以上")
            return resp.status, b"".join(chunks), headers, resp.url

    async def _login(self) -> None:
        """大学の Google アカウントでログインする(アカウント名を入れると統合認証に転送され、そのまま戻ってくる)。"""
        if self._login_tried:
            raise LoginRequired("大学の Google アカウントにログインできませんでした。")
        self._login_tried = True
        acct = google_account()
        gp = await self.page.context.new_page()
        try:
            await gp.goto("https://drive.google.com/drive/my-drive", wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 60
            typed = False
            while loop.time() < deadline:
                if gp.url.startswith("https://drive.google.com/drive"):
                    return
                if "accounts.google.com" in gp.url:
                    # 未設定なら、アカウントの選択画面にある大学のアカウント(@g.kogakuin.jp)を選ぶ
                    chooser = gp.locator(f"[data-identifier='{acct}']" if acct else "[data-identifier$='@g.kogakuin.jp']")
                    nxt = gp.locator("#identifierNext button:visible, #identifierNext:visible")
                    if await chooser.count():
                        await chooser.first.click()
                    elif "confirmidentifier" in gp.url and await nxt.count():
                        # 「本人確認」: アカウント名が入った状態で[次へ]を押すと統合認証に転送される
                        await nxt.first.click()
                        await asyncio.sleep(2)
                    elif not typed and acct and await gp.locator(EMAIL_INPUT).count():
                        await gp.locator(EMAIL_INPUT).first.fill(acct)
                        await gp.keyboard.press("Enter")
                        typed = True
                    elif await gp.locator("input[type=password]:visible").count():
                        break  # Google のパスワードを求められた(統合認証に転送されない)
                await asyncio.sleep(1)
            raise LoginRequired(
                "大学の Google アカウント(" + (acct or ".env の KULMS_GOOGLE_ACCOUNT が未設定") + ")に自動でログインできませんでした"
                f"(現在: {gp.url.split('?')[0]})。KUPORT_HEADLESS=0 で一度 capture.py を実行し、開いたブラウザで"
                " https://drive.google.com に大学のアカウントでログインしてください。"
            )
        finally:
            await gp.close()

    async def _get(self, url: str) -> tuple[bytes, dict, str]:
        for _ in range(2):
            if self._opener is None:
                self._opener = await self._make_opener()
            status, body, headers, final = await asyncio.to_thread(self._fetch, url)
            if "accounts.google.com" in final or (
                headers.get("content-type", "").startswith("text/html") and b"accounts.google.com/ServiceLogin" in body[:20000]
            ):
                await self._login()
                self._opener = None  # ログイン後の Cookie で作り直す
                continue
            if status in (403, 404):
                raise PortalError(f"Google ドライブのファイルを開けません(HTTP {status}。削除されたか、共有されていない可能性があります)。")
            if status >= 400:
                raise PortalError(f"Google ドライブから取り出せませんでした(HTTP {status})。")
            return body, headers, final
        raise PortalError("Google ドライブから取り出せませんでした(ログインできていません)。")

    async def _file(self, file_id: str, dest_dir: Path, fallback: str, doc_kind: str | None = None) -> dict:
        """ドライブのファイルを保存する。Google ドキュメント形式なら書き出す。ダウンロードが禁止されているファイルは、
        開くためのショートカット(.url)を置く。"""
        try:
            body, headers, _ = await self._get(
                f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t")
        except TooLarge as e:
            return self._shortcut(file_id, dest_dir, fallback, f"{e} と大きいため、取り出さずにショートカットを置いた")
        text = body.decode("utf-8", "replace") if headers.get("content-type", "").startswith("text/html") else None
        if text is not None:
            # ウイルススキャンできないファイル(暗号化・パスワード付き・大きいもの)は「このままダウンロード」の確認が出る
            form = BeautifulSoup(text, "html.parser").find("form", action=re.compile(r"drive\.usercontent\.google\.com/download"))
            if form is not None:
                if (m := SIZE_RE.search(text)) and float(m.group(1)) * 1024 ** " KMG".index(m.group(2).upper()) > MAX_FILE_BYTES:
                    return self._shortcut(file_id, dest_dir, fallback,
                                          f"{m.group(1)}{m.group(2).upper()}B と大きいため、取り出さずにショートカットを置いた")
                params = {i["name"]: i.get("value", "") for i in form.find_all("input", attrs={"name": True})}
                try:
                    body, headers, _ = await self._get(f"{form['action']}?{urlencode(params)}")
                except TooLarge as e:
                    return self._shortcut(file_id, dest_dir, fallback, f"{e} と大きいため、取り出さずにショートカットを置いた")
                text = body.decode("utf-8", "replace") if headers.get("content-type", "").startswith("text/html") else None
        if text is not None:
            kind = doc_kind
            if kind is None:  # Google ドキュメント形式のファイルは download では取れないので、種類を見て書き出す
                page_body, _, final = await self._get(f"https://drive.google.com/file/d/{file_id}/view")
                m = DOCS_RE.search(final) or DOCS_RE.search(page_body[:200000].decode("utf-8", "replace"))
                kind = m.group(1) if m else None
            if kind:
                try:
                    return await self._doc(kind, file_id, dest_dir, fallback)
                except LoginRequired:
                    raise
                except TooLarge as e:
                    return self._shortcut(file_id, dest_dir, fallback, f"{e} と大きいため、取り出さずにショートカットを置いた")
                except PortalError:
                    pass
            if re.search(r"権限がオーナーから付与されていません|オーナーと編集者だけ|download this file|ダウンロードできません", text):
                return self._shortcut(file_id, dest_dir, fallback)
            raise PortalError("Google ドライブのファイルを取り出せませんでした(ダウンロードが許可されていない可能性があります)。")
        name = download_name(headers.get("content-disposition", ""), fallback)
        path, written = save_bytes(dest_dir, name, body)
        return {"name": path.name, "path": str(path), "bytes": len(body), "new": written}

    @staticmethod
    def _shortcut(file_id: str, dest_dir: Path, title: str,
                  note: str = "オーナーがダウンロードを許可していないため、開くためのショートカットを置いた") -> dict:
        url = f"https://drive.google.com/file/d/{file_id}/view"
        body = ("[InternetShortcut]" + chr(13) + chr(10) + "URL=" + url + chr(13) + chr(10)).encode()
        path, written = save_bytes(dest_dir, safe_name(title) + ".url", body)
        return {"name": path.name, "path": str(path), "bytes": len(body), "new": written, "shortcut": True,
                "note": note}

    async def _doc(self, kind: str, doc_id: str, dest_dir: Path, fallback: str) -> dict:
        body, headers, _ = await self._get(f"https://docs.google.com/{kind}/d/{doc_id}/{EXPORT[kind]}")
        if headers.get("content-type", "").startswith("text/html"):
            raise PortalError("Google ドキュメントを書き出せませんでした(書き出しが許可されていない可能性があります)。")
        name = download_name(headers.get("content-disposition", ""), fallback)
        path, written = save_bytes(dest_dir, name, body)
        return {"name": path.name, "path": str(path), "bytes": len(body), "new": written}

    async def _folder(self, folder_id: str, dest_dir: Path, depth: int, out: list[dict]) -> None:
        body, _, _ = await self._get(f"https://drive.google.com/embeddedfolderview?id={folder_id}")
        text = body.decode("utf-8", "replace")
        entries = re.findall(
            r'<div class="flip-entry" id="entry-([\w-]+)"[\s\S]*?<a href="([^"]+)"[\s\S]*?'
            r'<div class="flip-entry-title">([^<]*)</div>', text)
        if not entries and "flip-entry" not in text:
            raise PortalError("Google ドライブのフォルダの中身を読めませんでした(共有されていない可能性があります)。")
        for i, (entry_id, href, title) in enumerate(entries):
            if len(out) >= FOLDER_MAX_FILES:
                # 黙って打ち切ると、全部保存できたように見えてしまう
                left = [htmlmod.unescape(t) for _, _, t in entries[i:]]
                out.append({"name": dest_dir.name, "error":
                            f"一度に取り出すのは {FOLDER_MAX_FILES} 個までなので、このフォルダの残り {len(left)} 件は取り出していません"
                            f"({'、'.join(left[:5])}{' など' if len(left) > 5 else ''})。ブラウザで開いてください: "
                            f"https://drive.google.com/drive/folders/{folder_id}"})
                return
            href, title = htmlmod.unescape(href), htmlmod.unescape(title)
            try:
                if FOLDER_RE.search(href):
                    if depth < FOLDER_DEPTH:
                        await self._folder(entry_id, dest_dir / safe_name(title), depth + 1, out)
                    else:
                        out.append({"name": title, "error":
                                    "フォルダの階層が深いため、中身を取り出していません。必要なら save_lms_link にこの URL を渡してください: "
                                    f"https://drive.google.com/drive/folders/{entry_id}"})
                elif m := DOCS_RE.search(href):
                    out.append(await self._file(m.group(2), dest_dir, title, doc_kind=m.group(1)))
                else:
                    out.append(await self._file(entry_id, dest_dir, title))
            except LoginRequired:
                raise
            except PortalError as e:
                out.append({"name": title, "error": str(e)})

    async def save(self, url: str, dest_dir: Path, fallback: str = "download") -> list[dict]:
        """共有リンク url の中身を dest_dir に保存し、保存したファイル [{name, path, bytes, new}] を返す。"""
        if m := FOLDER_RE.search(url):
            out: list[dict] = []
            # fallback(資料名)があればそのフォルダを作る。空なら dest_dir に直接入れる
            await self._folder(m.group(1), dest_dir / safe_name(fallback) if fallback else dest_dir, 1, out)
            return out
        if m := DOCS_RE.search(url):
            return [await self._file(m.group(2), dest_dir, fallback, doc_kind=m.group(1))]
        if m := FILE_RE.search(url):
            return [await self._file(m.group(1), dest_dir, fallback)]
        raise PortalError(f"Google ドライブ・ドキュメントのリンクではありません: {url}")
