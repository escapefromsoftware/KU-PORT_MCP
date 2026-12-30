"""Ku-Port をブラウザ(Playwright + Edge・Chrome・Chromium)で操作して、各画面の HTML を取ってくる層。

- 解析はしない(kuport/parsers.py の担当)。ここは「目的の画面を表示して HTML を返す」ことだけに責任を持つ。
- Ku-Port は JSF なので URL 直打ちでの遷移はできない。毎回トップを開き、メニューの文字を頼りに遷移する。
- 要素 ID は j_idtNNN の自動採番で変わるので、画面上の文字列・title 属性・意味のある固定 ID で要素を探す。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import re
import shlex
import struct
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from dotenv import load_dotenv
# ToolError を継承すると、MCP SDK がメッセージをそのままクライアント(Claude)に返す。
# 普通の例外だと「Error executing tool」だけになり、手動ログインの案内などが伝わらない
from mcp.server.mcpserver.exceptions import ToolError
from playwright.async_api import APIRequestContext, BrowserContext, Page, Playwright, async_playwright

ROOT = Path(__file__).resolve().parent.parent
# 下の設定を .env にも書けるよう先に読む(すでに環境変数にある値は上書きしない)
load_dotenv(ROOT / ".env")

# 使うブラウザ(Playwright の channel)。KUPORT_BROWSER で選ぶ。
# 既定は、標準で入っている Edge。Linux では Playwright が用意する Chromium(`playwright install` で入る。ARM でも動く)
BROWSER_NAMES = {"msedge": "Edge", "chrome": "Chrome", "chromium": "Chromium"}
_browser = (os.getenv("KUPORT_BROWSER") or ("chromium" if sys.platform.startswith("linux") else "msedge")).strip().lower()
BROWSER_CHANNEL = "msedge" if _browser == "edge" else _browser
BROWSER_NAME = BROWSER_NAMES.get(BROWSER_CHANNEL, BROWSER_CHANNEL)

# ブラウザのプロファイル(Cookie)の置き場所。同じプロファイルは同時に1つのブラウザしか開けないので、
# Claude Code とデスクトップアプリのように複数のクライアントから使うときは KUPORT_PROFILE_DIR で分ける。
# ブラウザの種類が違うとプロファイルの中身も違うので、Edge 以外の既定は profile-<ブラウザ> にする
PROFILE_DIR = ROOT / (
    os.getenv("KUPORT_PROFILE_DIR") or ("profile" if BROWSER_CHANNEL == "msedge" else f"profile-{BROWSER_CHANNEL}")
)

# 別のプロセス(他の MCP クライアント)がプロファイルを使っていたら、このファイルを置いて手放してもらう。
# 使っている側は定期的にこれを見て、自分の起動より新しい依頼があれば Edge を閉じる(後から来た側が優先)
RELEASE_REQUEST = PROFILE_DIR / "kuport-release-request"
TAKEOVER_TIMEOUT_S = 45

# 画面遷移や Ajax の待ち時間(ミリ秒)
NAV_TIMEOUT_MS = 30_000
OTP_TRANSITION_GRACE_S = 5.0
SCREEN_CODE_RE = re.compile(r"\[([A-Z][a-z]{2}\d{3})\]")
TOTP_SETUP_URL = "https://slink.secioss.com/user/index.php?app=qrsecret&st=ga"
AUTH_STAGE_SHORT_WINDOW_S = 10.0
AUTH_STAGE_SHORT_LIMIT = 3
AUTH_STAGE_LONG_WINDOW_S = 600.0
AUTH_STAGE_LONG_LIMIT = 5
_BASE32_SECRET_RE = re.compile(r"[A-Z2-7]{16,}")
_SYLLABUS_COURSE_CODE_RE = re.compile(r"\b[A-Z]\d{6,10}\b")
_PARTIAL_UPDATE_RE = re.compile(r'<update\s+id="([^"]+)">\s*<!\[CDATA\[([\s\S]*?)\]\]>\s*</update>')


def _extract_timetable_state(html: str, page_url: str) -> dict | None:
    """学生時間割表(Kmd008)の送信先・フォーム値・授業コード→シラバスボタン ID を取り出す(KLPF 方式)。"""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id="funcForm")
    if form is None:
        return None
    action = urljoin(page_url, form.get("action") or "")
    fields: list[tuple[str, str]] = []
    for inp in form.find_all(["input", "select", "textarea"]):
        name = inp.get("name")
        if not name or inp.has_attr("disabled"):
            continue
        if inp.name == "input":
            kind = (inp.get("type") or "text").lower()
            if kind in ("submit", "button", "image", "reset", "file"):
                continue
            if kind in ("checkbox", "radio") and not inp.has_attr("checked"):
                continue
            fields.append((name, inp.get("value", "")))
        elif inp.name == "select":
            sel = inp.find("option", selected=True) or inp.find("option")
            if sel is not None:
                fields.append((name, sel.get("value", sel.get_text())))
        else:
            fields.append((name, inp.get_text()))
    buttons: dict[str, str] = {}
    for cell in soup.select("div.jugyo-info"):
        btn = cell.find("button", attrs={"title": "シラバス照会画面を表示します。"})
        if btn is None or not btn.get("id"):
            continue
        for m in _SYLLABUS_COURSE_CODE_RE.finditer(cell.get_text(" ")):
            buttons.setdefault(m.group(0), btn["id"])
    if not action or not buttons:
        return None
    # 表示している年度(「2026年度 後期(4Q)」の見出し)
    legend = next((m for node in soup.select("fieldset legend") if (m := re.search(r"(\d{4})年度", node.get_text()))), None)
    return {"action": action, "fields": fields, "buttons": buttons, "year": int(legend[1]) if legend else None}


def _academic_year_now() -> int:
    today = datetime.now(timezone(timedelta(hours=9)))
    return today.year - (today.month < 4)


def _parse_partial_updates(xml_text: str) -> list[tuple[str, str]]:
    return _PARTIAL_UPDATE_RE.findall(xml_text or "")


def _merge_partial_fields(fields: list[tuple[str, str]], updates: list[tuple[str, str]]) -> list[tuple[str, str]]:
    repl: dict[str, str] = {}
    for uid, content in updates:
        if "ViewState" in uid:
            repl["javax.faces.ViewState"] = content.strip()
        elif "rx-token" in content:
            s = BeautifulSoup(content, "html.parser")
            for inp in s.find_all("input", attrs={"name": True}):
                repl[inp["name"]] = inp.get("value", "")
    if not repl:
        return list(fields)
    return [(k, repl.get(k, v)) for k, v in fields]


def _wrap_syllabus_panel(panel_html: str) -> str:
    return (
        '<div id="pkx02301:dialog" role="dialog" aria-hidden="false">'
        '<span class="ui-dialog-title">シラバス照会</span>'
        f"{panel_html}</div>"
    )


def normalize_totp_secret(raw: str | None) -> str:
    """Base32 の TOTP 秘密鍵、または otpauth://totp/... URI を正規化して返す。不正なら空文字。"""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    if text.lower().startswith("otpauth://"):
        try:
            parts = urlsplit(text)
        except ValueError:
            return ""
        if parts.scheme.lower() != "otpauth" or parts.netloc.lower() != "totp":
            return ""
        secrets = parse_qs(parts.query).get("secret")
        text = secrets[0] if secrets else ""
    cleaned = re.sub(r"[\s=-]+", "", text).upper()
    return cleaned if _BASE32_SECRET_RE.fullmatch(cleaned) else ""


def generate_totp(secret: str, *, period: int = 30, digits: int = 6, now: float | None = None) -> str | None:
    """RFC 6238(HMAC-SHA1)の TOTP コードを生成する。秘密鍵が不正なら None。"""
    normalized = normalize_totp_secret(secret)
    if not normalized or period <= 0 or digits <= 0:
        return None
    pad_len = (-len(normalized)) % 8
    try:
        key = base64.b32decode(normalized + ("=" * pad_len), casefold=True)
    except Exception:
        return None
    if not key:
        return None
    ts = time.time() if now is None else now
    counter = int(ts // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10 ** digits):0{digits}d}"


class PortalError(ToolError):
    """ポータル操作の失敗。メッセージはそのまま Claude に返すので、利用者がやるべきことを書く。"""


class NotSent(PortalError):
    """確定のボタンを押す前に止まった(か、受け付けられなかったことが確実な)失敗。何も確定していないので、確認からすぐやり直せる。"""


class LoginRequired(PortalError):
    """自動ログインできず、手動ログイン(ワンタイムパスワード等)が必要な状態。"""


class SessionLost(PortalError):
    """操作中にポータル側でセッションが切られた(別の場所でのログインや時間切れ)。ログインし直して再試行する。"""


# セッションが切られたときにポータルが出す画面の文言
LOGGED_OUT_TEXT = "自動的にログアウトされました"
SHOW_ALL_TITLE = "このグループに配信されているすべての掲示を表示します。"
ATTACH_TITLE = "登録されている添付ファイルを表示します。"


def _ps_quote(value: str) -> str:
    # PowerShell の単一引用符文字列にする(中の ' は '' に重ねる)
    return "'" + value.replace("'", "''") + "'"


def _command(*args: str, windows: bool) -> str:
    """このサーバーを動かしている Python で args を実行するコマンド。Playwright が入っている Python でないと動かないので、
    .venv を使っていてもいなくても正しいものになるよう、今の Python の場所をそのまま使う。"""
    if windows:
        return " ".join(["&", _ps_quote(sys.executable), *args])
    return " ".join([shlex.quote(sys.executable), *args])


def manual_login_instructions(root: Path = ROOT, profile_dir: Path = PROFILE_DIR, windows: bool = os.name == "nt") -> str:
    """手動ログインの案内文。PowerShell(Windows 以外ではシェル)にそのまま貼り付けられるコマンドを含める。

    プロファイルは MCP が実際に使っているもの(PROFILE_DIR)を絶対パスで指定する。
    """
    run = _command("capture.py", windows=windows)
    if windows:
        shell = "PowerShell"
        commands = "\n".join([
            f"Set-Location -LiteralPath {_ps_quote(str(root))}",
            f"$env:KUPORT_PROFILE_DIR = {_ps_quote(str(profile_dir))}",
            f"$env:KUPORT_BROWSER = {_ps_quote(BROWSER_CHANNEL)}",
            run,
        ])
    else:
        shell = "デスクトップ画面のあるターミナル"
        commands = "\n".join([
            f"cd {shlex.quote(str(root))}",
            f"export KUPORT_PROFILE_DIR={shlex.quote(str(profile_dir))}",
            f"export KUPORT_BROWSER={shlex.quote(BROWSER_CHANNEL)}",
            run,
        ])
    return (
        f"手動ログインが必要です。次の4行を{shell}に貼り付けて実行し、開いた {BROWSER_NAME} でログイン"
        "(ワンタイムパスワード含む)してから、ターミナルで q を入力して Enter を押してください。"
        "その後、もう一度ツールを呼んでください。\n" + commands
    )


def launch_problem(error: str, windows: bool = os.name == "nt") -> str | None:
    """ブラウザの起動エラーが、待っても直らないもの(ブラウザがないなど)なら、その直し方。それ以外は None。"""
    if re.search(r"Executable doesn't exist|is not found at|missing dependencies", error):
        # --with-deps は Linux で足りないライブラリも入れる(管理者のパスワードを聞かれることがある)
        install = _command("-m", "playwright", "install", *([] if windows else ["--with-deps"]), BROWSER_CHANNEL, windows=windows)
        return (f"{BROWSER_NAME} か、その動作に必要なライブラリが入っていません。次を実行して入れてください"
                f"(ほかのブラウザを使うなら .env の KUPORT_BROWSER に {' / '.join(BROWSER_NAMES)} のどれかを書く)。\n{install}")
    if "XServer" in error:
        return ("画面(デスクトップ)のない環境なので、ブラウザを表示できません。普段は .env の KUPORT_HEADLESS を 1 にしてください。"
                "手動ログインだけは画面が要ります(README の「画面のない Linux サーバー」)。")
    return None


def fit_name(name: str, limit: int = 200) -> str:
    """Linux ではファイル名が255バイトまで(日本語は1文字3バイト)なので、拡張子を残して limit バイトに切り詰める。
    Windows は文字数で数えるので、そのまま返す(連番や .part を足しても収まるよう、limit は小さめにする)。"""
    if os.name == "nt" or len(name.encode("utf-8")) <= limit:
        return name
    stem, dot, suffix = name.rpartition(".")
    if not stem or len(suffix) > 10:
        stem, dot, suffix = name, "", ""
    room = limit - len(f"{dot}{suffix}".encode("utf-8"))
    return stem.encode("utf-8")[:room].decode("utf-8", "ignore").rstrip() + dot + suffix


class Portal:
    def __init__(self) -> None:
        load_dotenv(ROOT / ".env")
        self.url = os.getenv("PORTAL_URL") or ""
        self.user_id = os.getenv("KUPORT_ID") or ""
        self.password = os.getenv("KUPORT_PASSWORD") or ""
        self.totp_secret = normalize_totp_secret(os.getenv("KUPORT_TOTP_SECRET"))
        self._auth_attempts: dict[str, list[float]] = {}
        self._auth_blocked_reason: str | None = None
        self._timetable_state: tuple[float, dict] | None = None
        # デバッグ時は KUPORT_HEADLESS=0 にするとブラウザが見える
        self.headless = os.getenv("KUPORT_HEADLESS", "1") != "0"
        # 最後の操作からこの秒数だけ使われなければ Edge を閉じ、プロファイルを手放す(capture.py や他のクライアントが使えるように)。
        # 0 なら操作のたびに閉じる。負の数なら閉じない(サーバー終了まで開いたまま)
        try:
            self.idle_seconds = float(os.getenv("KUPORT_IDLE_SECONDS", "60"))
        except ValueError:
            self.idle_seconds = 60.0
        self._watch_task: asyncio.Task | None = None
        self._last_used = 0.0
        self._started_at = 0.0  # Edge を起動した時刻(time.time())。これより古い解放依頼は無視する
        self._lock = asyncio.Lock()
        self._pw: Playwright | None = None
        self._ctx: BrowserContext | None = None
        self._page: Page | None = None
        self._http_open = False  # ブラウザなしの HTTP(http_context)を使っているか
        # 閉じる直前に呼ぶ async 関数(Ku-LMS が、開き直さずに済むようセッションを控えておくのに使う)
        self.before_close: list = []

    # ------------------------------------------------------------------ 起動・終了

    async def _start(self) -> Page:
        if self._page and not self._page.is_closed():
            return self._page
        if not self.url:
            raise PortalError(f"{ROOT / '.env'} に PORTAL_URL が設定されていません(.env.example をコピーして作ってください)。")
        if self._pw is None:
            self._pw = await async_playwright().start()
        self._ctx = await self._launch()
        self._started_at = time.time()
        self._ensure_watch()
        self._page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        self._page.set_default_timeout(NAV_TIMEOUT_MS)
        return self._page

    def _ensure_watch(self) -> None:
        self._last_used = asyncio.get_running_loop().time()
        if self._watch_task is None or self._watch_task.done():
            self._watch_task = asyncio.create_task(self._watch())

    async def http_context(self, cookies: list[dict], user_agent: str) -> APIRequestContext:
        """ブラウザを起動せず(プロファイルも使わず)に、渡した Cookie で HTTP だけを送る入れ物を作る。
        ブラウザと同じく、しばらく使われなければ _watch が閉じる。"""
        if self._pw is None:
            self._pw = await async_playwright().start()
        http = await self._pw.request.new_context(
            storage_state={"cookies": cookies, "origins": []}, user_agent=user_agent)
        self._http_open = True
        self._ensure_watch()
        return http

    async def _launch(self) -> BrowserContext:
        """Edge を起動する。プロファイルが使用中なら、使っている側に解放を依頼して起動をやり直す。"""
        if BROWSER_CHANNEL not in BROWSER_NAMES:
            raise PortalError(
                f"KUPORT_BROWSER={BROWSER_CHANNEL} には対応していません。使えるのは {', '.join(BROWSER_NAMES)} です。"
            )
        loop = asyncio.get_running_loop()
        deadline = None
        while True:
            try:
                ctx = await self._pw.chromium.launch_persistent_context(
                    str(PROFILE_DIR),
                    channel=BROWSER_CHANNEL,
                    headless=self.headless,
                    viewport={"width": 1280, "height": 900},
                    timeout=NAV_TIMEOUT_MS,
                )
            except Exception as e:
                if problem := launch_problem(str(e)):
                    RELEASE_REQUEST.unlink(missing_ok=True)
                    raise PortalError(problem) from e
                if deadline is None:
                    deadline = loop.time() + TAKEOVER_TIMEOUT_S
                elif loop.time() >= deadline:
                    RELEASE_REQUEST.unlink(missing_ok=True)
                    raise PortalError(
                        "ブラウザを起動できませんでした。profile/ を別のブラウザが使っていて、解放を依頼しても手放されませんでした。"
                        "capture.py を開いていたら閉じてください。古い版の KU-PORT MCP が動いているクライアントがあれば、再起動してください。"
                        f"\n詳細: {e}"
                    ) from e
                # 毎回更新する(使っている側が一度閉じてすぐ開き直しても、依頼が新しいまま見えるように)
                try:
                    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
                    RELEASE_REQUEST.touch()
                except OSError:
                    pass
                await asyncio.sleep(1.5)
                continue
            if deadline is not None:
                RELEASE_REQUEST.unlink(missing_ok=True)
            return ctx

    def _release_requested(self) -> bool:
        try:
            return RELEASE_REQUEST.stat().st_mtime > self._started_at
        except OSError:
            return False

    def _idle(self) -> bool:
        return self.idle_seconds >= 0 and asyncio.get_running_loop().time() - self._last_used >= self.idle_seconds

    def _should_close(self) -> bool:
        if self._ctx is not None:
            return self._idle() or self._release_requested()
        return self._http_open and self._idle()  # プロファイルは使っていないので、解放の依頼は関係ない

    async def _watch(self) -> None:
        """Edge(か、ブラウザなしの HTTP)を開いている間、1秒ごとに「しばらく使われていない」「他から解放を頼まれた」を
        確認し、該当すれば閉じる。操作中はロックが空くまで待つので、実行中のツールを途中で止めることはない。"""
        while self._ctx is not None or self._http_open:
            await asyncio.sleep(1)
            if not self._should_close():
                continue
            async with self._lock:
                # ロック待ちの間に操作があれば _last_used が新しくなっているので、条件を確認し直す
                if self._should_close():
                    await self.close()

    async def close(self) -> None:
        """Edge と Playwright を閉じ、保持している参照を空にする(途中で失敗しても参照は必ず空にする)。"""
        for hook in getattr(self, "before_close", ()):
            try:
                await asyncio.wait_for(hook(), 3)
            except Exception:
                pass  # 控えを取れなくても、次に使うときログインし直すだけ
        try:
            if self._ctx:
                try:
                    await self._ctx.close()
                except Exception:
                    pass
            if self._pw:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
        finally:
            self._pw = self._ctx = self._page = None
            self._http_open = False
            self._timetable_state = None

    # ------------------------------------------------------------------ 共通ヘルパー

    @staticmethod
    async def _settle(page: Page, timeout: int = 10_000) -> None:
        # 通信が落ち着くまで待つ。定期通信でネットワークが静かにならない画面もあるのでタイムアウトは無視
        try:
            await page.wait_for_load_state("networkidle", timeout=timeout)
        except Exception:
            pass

    @staticmethod
    async def _wait_ajax_idle(page: Page, timeout: int = 8_000) -> None:
        """PrimeFaces / jQuery の Ajax キューが空になるまで待つ(networkidle の固定 500ms 待ちを避ける)。"""
        try:
            await page.wait_for_function(
                """() => (!window.jQuery || jQuery.active === 0)
                    && (!window.PrimeFaces || !PrimeFaces.ajax || !PrimeFaces.ajax.Queue
                        || PrimeFaces.ajax.Queue.isEmpty())""",
                timeout=timeout,
            )
        except Exception:
            pass

    @staticmethod
    async def _content(page: Page) -> str:
        # 遷移の途中だと content() が失敗するので、少し待ってやり直す
        for _ in range(20):
            try:
                return await page.content()
            except Exception:
                await asyncio.sleep(0.2)
        return await page.content()

    async def _is_portal(self, page: Page) -> bool:
        # ログイン済みの Ku-Port 画面には上部メニュー(menuForm:mainMenu)がある
        if "ku-port" not in page.url:
            return False
        try:
            return await page.locator("[id='menuForm:mainMenu']").count() > 0
        except Exception:
            return False

    @staticmethod
    async def _has_screen(page: Page, code: str) -> bool:
        """今の画面に画面コード [code] が出ているか(_wait_screen が成功とみなすのと同じ基準)。"""
        try:
            return bool(await page.evaluate(
                "(m) => !!document.documentElement && document.documentElement.textContent.includes(m)", f"[{code}]"
            ))
        except Exception:
            return False

    async def _wait_screen(self, page: Page, code: str, timeout_ms: int = NAV_TIMEOUT_MS) -> str:
        """本文に画面コード [code] が出るまで待って HTML を返す。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000
        marker = f"[{code}]"
        while loop.time() < deadline:
            try:
                state = await page.evaluate(
                    """([m, lo]) => {
                        const t = document.documentElement ? document.documentElement.textContent : '';
                        if (t.includes(m)) return 'ok';
                        if (t.includes(lo)) return 'out';
                        return '';
                    }""",
                    [marker, LOGGED_OUT_TEXT],
                )
            except Exception:
                state = ""
            if state == "ok":
                await self._wait_ajax_idle(page, 5_000)
                return await self._content(page)
            if state == "out":
                raise SessionLost("ポータルから自動ログアウトされました。")
            await asyncio.sleep(0.1)
        found = SCREEN_CODE_RE.search(await self._content(page))
        raise PortalError(f"画面 {code} に遷移できませんでした(現在: {found.group(1) if found else page.url})。")

    # ------------------------------------------------------------------ ログイン

    async def _wait_portal_ready(self, page: Page, need_top: bool = True, timeout_s: float = 15.0) -> bool:
        """Ku-Port の初期画面読み込み完了か、認証画面への遷移まで待つ。ポータルに入れたら True。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            url = page.url
            if "timeout.cgi" in url or "otplogin" in url:
                return False
            if "secioss" in url:
                try:
                    if await page.locator(
                        "#username_input:visible, input[type='password']:visible, "
                        "#otp_send_button:visible, #otp_resend_button:visible"
                    ).count():
                        return False
                except Exception:
                    pass
            elif "ku-port" in url:
                try:
                    ready = await page.evaluate(
                        """(needTop) => {
                            if (!document.getElementById('menuForm:mainMenu')) return false;
                            if (window.jQuery && jQuery.active !== 0) return false;
                            if (window.PrimeFaces && PrimeFaces.ajax && PrimeFaces.ajax.Queue
                                && !PrimeFaces.ajax.Queue.isEmpty()) return false;
                            if (!needTop) return true;
                            const d = document.querySelector('.dateDisp');
                            return !!(d && d.textContent && d.textContent.trim());
                        }""",
                        need_top,
                    )
                    if ready:
                        return True
                except Exception:
                    pass
            await asyncio.sleep(0.1)
        return await self._is_portal(page)

    async def _goto_top(self, *, for_menu: bool = False, force: bool = False) -> Page:
        """トップ画面を開く。セッションが切れていれば自動ログインする。"""
        page = await self._start()
        if not force and await self._is_portal(page) and not await self._logged_out():
            if for_menu:
                return page
            # すでに Ku-Port にいれば、ヘッダーのロゴでトップに戻る(SAML や大量の静的資産の再読込を避ける)
            logo = page.locator("a[onclick*='headerForm:logo']")
            if await logo.count():
                try:
                    async with page.expect_response(
                        lambda r: r.request.method == "POST" and ".xhtml" in r.url, timeout=10_000
                    ):
                        await logo.first.dispatch_event("click")
                    await asyncio.sleep(0.05)
                    if await self._wait_portal_ready(page, need_top=True, timeout_s=10.0) and not await self._logged_out():
                        return page
                except Exception:
                    pass  # 失敗したら下の通常遷移にフォールバック
        await page.goto(self.url, wait_until="domcontentloaded")
        if await self._wait_portal_ready(page, need_top=not for_menu):
            return page
        await self._login(page)
        await self._wait_portal_ready(page, need_top=not for_menu, timeout_s=10.0)
        return page

    async def _otp_required(self, page: Page) -> bool:
        """OTP URL は認証済みでも一瞬通る。自動転送を待ってから手動認証と判断する。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + OTP_TRANSITION_GRACE_S
        while True:
            try:
                pending = "otplogin" in page.url or bool(await page.locator(
                    "#otp_send_button:visible, #otp_resend_button:visible, "
                    "input[name*='otp' i]:visible, input[id*='otp' i]:visible"
                ).count())
                if not pending:
                    return False
                if loop.time() >= deadline:
                    return True
            except Exception:
                # 転送中は DOM を読めないことがある。読み取り失敗を OTP 要求と決めつけない。
                if loop.time() >= deadline:
                    return False
            await asyncio.sleep(min(0.1, max(0, deadline - loop.time())))

    def reload_credentials(self) -> None:
        """`.env` を読み直し、統合認証の ID・パスワード・TOTP 秘密鍵を更新してロックを解除する。"""
        load_dotenv(ROOT / ".env", override=True)
        self.url = os.getenv("PORTAL_URL") or ""
        self.user_id = os.getenv("KUPORT_ID") or ""
        self.password = os.getenv("KUPORT_PASSWORD") or ""
        self.totp_secret = normalize_totp_secret(os.getenv("KUPORT_TOTP_SECRET"))
        self.reset_auth_lock()

    def reset_auth_lock(self) -> None:
        """自動ログインの再送上限停止状態を解除する。"""
        self._auth_attempts = {}
        self._auth_blocked_reason = None

    def _claim_auth_attempt(self, stage: str, *, now: float | None = None) -> None:
        """認証段階ごとの送信回数を制限する(KLPF 方式: 10秒で3回超・10分で5回超で停止)。"""
        blocked = getattr(self, "_auth_blocked_reason", None)
        if blocked:
            raise LoginRequired(blocked)
        ts = time.time() if now is None else now
        attempts_map = self.__dict__.setdefault("_auth_attempts", {})
        history = [t for t in attempts_map.get(stage, []) if isinstance(t, (int, float)) and t <= ts and ts - t < AUTH_STAGE_LONG_WINDOW_S]
        short_count = sum(1 for t in history if ts - t < AUTH_STAGE_SHORT_WINDOW_S)
        if short_count >= AUTH_STAGE_SHORT_LIMIT or len(history) >= AUTH_STAGE_LONG_LIMIT:
            reason = "自動ログインの再送上限に達したため停止しました。ID・パスワード・TOTP 秘密鍵を確認してから解除してください。"
            self._auth_blocked_reason = reason
            attempts_map[stage] = history
            raise LoginRequired(reason)
        history.append(ts)
        attempts_map[stage] = history

    def _clear_auth_attempts(self) -> None:
        self._auth_attempts = {}
        self._auth_blocked_reason = None

    async def _login(self, page: Page) -> None:
        """統合認証(SECIOSS)でユーザー名 → パスワード → TOTP(設定時)を入力する。ワンタイムパスワード未設定なら手動に回す。"""
        blocked = getattr(self, "_auth_blocked_reason", None)
        if blocked:
            raise LoginRequired(blocked)
        manual = manual_login_instructions()
        if not (self.user_id and self.password):
            raise LoginRequired(
                "ログインが切れています。.env に KUPORT_ID と KUPORT_PASSWORD を設定すると自動ログインできます。"
                "設定しない場合は" + manual
            )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        user_done = pass_done = otp_done = False
        reopened = 0
        while loop.time() < deadline:
            if await self._is_portal(page):
                self._clear_auth_attempts()
                return
            # 古いログイン状態が残っていると、認証サイトはタイムアウトのページ(timeout.cgi)を出して、その状態を消す。
            # このページには入力欄がないので、ポータルを開き直してログイン画面に進む
            if "timeout.cgi" in page.url and reopened < 2:
                self._claim_auth_attempt("sso-timeout")
                reopened += 1
                try:
                    await page.goto(self.url, wait_until="domcontentloaded")
                except Exception:
                    pass  # 画面遷移中の一時的なエラーは無視して次のループで再確認
                continue
            if "ku-port" in page.url:
                try:
                    btns = page.locator("button:visible")
                    btn_count = await btns.count()
                    for idx in range(min(btn_count, 10)):
                        b = btns.nth(idx)
                        label = re.sub(r"\s+", " ", (await b.inner_text()) or "").strip()
                        if label == "ログイン" or "再ログインはこちら" in label:
                            self._claim_auth_attempt("kuport-entry")
                            await b.click()
                            await asyncio.sleep(0.2)
                            break
                except LoginRequired:
                    raise
                except Exception:
                    pass
            if await self._otp_required(page):
                secret = normalize_totp_secret(getattr(self, "totp_secret", ""))
                if secret and not otp_done:
                    otp_box = page.locator(
                        "input#password_input.onetime_input:visible, "
                        "input[autocomplete='one-time-code']:visible, "
                        "input[name*='otp' i]:visible, input[id*='otp' i]:visible"
                    )
                    try:
                        has_box = await otp_box.count() > 0
                    except Exception:
                        has_box = False
                    code = generate_totp(secret) if has_box else None
                    if code and has_box:
                        self._claim_auth_attempt("otp")
                        await otp_box.first.fill(code)
                        for evt in ("input", "change"):
                            try:
                                await otp_box.first.dispatch_event(evt)
                            except Exception:
                                pass
                        remember = page.locator("input#remember[name='remember']")
                        try:
                            if await remember.count() and not await remember.first.is_checked():
                                await remember.first.click()
                        except Exception:
                            pass
                        submit_btn = page.locator("#login_button:enabled")
                        try:
                            if await submit_btn.count():
                                await submit_btn.first.click()
                            else:
                                await otp_box.first.press("Enter")
                        except Exception:
                            await otp_box.first.press("Enter")
                        otp_done = True
                        await asyncio.sleep(0.3)
                        continue
                raise LoginRequired("ワンタイムパスワード(多要素認証)が必要です。" + manual)
            try:
                user = page.locator("#username_input:visible, input[name='username']:visible")
                pw = page.locator("input[type='password']:visible")
                if not user_done and await user.count():
                    self._claim_auth_attempt("username")
                    await user.first.fill(self.user_id)
                    # 「次へ」ボタンは入力欄の change イベントで有効になる作りなので、明示的に発火させる
                    await user.first.dispatch_event("change")
                    await page.locator("#login_button:enabled").click()
                    user_done = True
                elif not pass_done and await pw.count():
                    self._claim_auth_attempt("password")
                    await pw.first.fill(self.password)
                    await pw.first.dispatch_event("change")
                    await pw.first.press("Enter")
                    pass_done = True
                elif (pass_done or otp_done) and "secioss" in page.url:
                    # パスワード/OTP 送信後も認証画面のまま → エラー表示があれば失敗とみなす
                    body = await page.locator("body").inner_text()
                    if re.search(r"(正しくありません|失敗|エラー|invalid|一致しません)", body, re.I):
                        raise LoginRequired("自動ログインに失敗しました(ID/パスワード/TOTP 秘密鍵を確認してください)。" + manual)
            except LoginRequired:
                raise
            except Exception:
                pass  # 画面遷移中の一時的なエラーは無視して次のループで再確認
            await asyncio.sleep(0.2)
        raise LoginRequired(f"自動ログインがタイムアウトしました(現在: {page.url})。" + manual)

    # ------------------------------------------------------------------ 画面遷移

    async def _open_menu(self, label: str, code: str) -> Page:
        """上部メニューの項目(表示文字で指定)を開き、画面 code になるまで待つ。"""
        page = await self._goto_top(for_menu=True)
        if await self._has_screen(page, code):
            # すでに同じ画面にいると、押したメニューの遷移が終わる前でも [code] が見つかって成功に見え、
            # 前の検索条件(年度・キーワードなど)のままの古い画面を読んでしまう。ヘッダーのロゴでトップに戻ってから押す
            # (ポータルの読み込み直しより速い)。戻っても同じ画面のままなら、トップを開き直す
            page = await self._goto_top()
            if await self._has_screen(page, code):
                page = await self._goto_top(for_menu=True, force=True)
        # サブメニューは非表示なので、クリックイベントを直接送る(onclick → フォーム送信で遷移)。
        # すでに Ku-Port にいるときはそのままメニューを押し、失敗したらトップを開き直してやり直す
        for attempt in range(3):
            link = page.locator("a.ui-menuitem-link").filter(
                has=page.locator("span.ui-menuitem-text", has_text=re.compile(rf"^\s*{re.escape(label)}\s*$"))
            )
            if not await link.count():
                if attempt == 0:
                    page = await self._goto_top(for_menu=True, force=True)
                    continue
                raise PortalError(f"メニュー「{label}」が見つかりません。ポータルの画面構成が変わった可能性があります。")
            try:
                async with page.expect_response(
                    lambda r: r.request.method == "POST" and ".xhtml" in r.url, timeout=8_000
                ):
                    await link.first.dispatch_event("click")
                await asyncio.sleep(0.05)
                await self._wait_ajax_idle(page, 5_000)
            except Exception:
                pass
            try:
                await self._wait_screen(page, code, timeout_ms=10_000)
                return page
            except SessionLost:
                raise
            except PortalError:
                if attempt == 2:
                    raise
                page = await self._goto_top(for_menu=True, force=True)
        return page

    async def _open_dialog(self, page: Page, trigger, dialog_id: str) -> str:
        """trigger をクリックしてダイアログを開き、その状態の HTML を返してからダイアログを閉じる。"""
        await trigger.click()
        dialog = page.locator(f"[id='{dialog_id}'][aria-hidden='false']")
        await dialog.wait_for(state="visible")
        await self._wait_ajax_idle(page, 5_000)
        html = await self._content(page)
        try:
            await dialog.locator(".ui-dialog-titlebar-close").first.click()
        except Exception:
            pass  # 閉じられなくても次回はトップから開き直すので問題ない
        return html

    # ------------------------------------------------------------------ 再試行の枠組み

    async def _run(self, op):
        """操作 op を排他実行する。途中でポータルからログアウトされていたら、ログインし直して1回だけやり直す。"""
        async with self._lock:
            try:
                for attempt in range(2):
                    try:
                        return await op()
                    except LoginRequired:
                        # 手動ログイン(capture.py)が同じプロファイルで Edge を開けるよう、こちらの Edge を閉じておく
                        await self.close()
                        raise
                    except Exception as e:
                        if attempt == 0 and await self._logged_out():
                            continue  # 次の op() はトップを開き直すところから始まるので、そこで再ログインされる
                        if isinstance(e, PortalError):
                            raise
                        # Playwright のタイムアウトなど想定外の例外も、内容が Claude に伝わるよう PortalError にする
                        raise PortalError(f"ポータル操作中にエラーが発生しました: {type(e).__name__}: {str(e)[:500]}") from e
            finally:
                # 成功・失敗どちらでも、ここから idle_seconds 秒使われなければ _watch が Edge を閉じる
                self._last_used = asyncio.get_running_loop().time()

    async def _run_once(self, op):
        """予約・取消など、2回送ると困る操作 op を排他実行する。_run と違い、失敗しても自動でやり直さない
        (確定ボタンを押した後に失敗すると、実は予約できていたのに二重に送ってしまうため)。"""
        async with self._lock:
            try:
                return await op()
            except LoginRequired:
                await self.close()
                raise
            except PortalError:
                raise
            except Exception as e:
                raise PortalError(f"操作中にエラーが発生しました: {type(e).__name__}: {str(e)[:500]}") from e
            finally:
                self._last_used = asyncio.get_running_loop().time()

    async def _run_commit(self, op, progress: dict):
        """_run_once と同じだが、確定のボタンを押す前(progress["sent"] が True になる前)の失敗は NotSent にする。
        op は、ボタンを押す直前に progress["sent"] = True とすること。"""
        try:
            return await self._run_once(op)
        except NotSent:
            raise
        except PortalError as e:
            if progress["sent"]:
                raise
            raise NotSent(f"{e}\nまだ確定していません。confirm_token なしで呼び直して、確認からやり直してください。") from e

    async def open_sso(self, url: str, host: str) -> Page:
        """統合認証(SECIOSS)でログインする学内サイトの url を開く。SECIOSS にログインしていなければ、
        Ku-Port のトップを開いて自動ログインしてから開き直す。host はログイン後にいるはずのホスト名。"""
        page = await self._start()
        for attempt in range(2):
            await page.goto(url, wait_until="domcontentloaded")
            # SAML の自動 POST で何度か転送されるので、目的のホストに着くか、ログイン画面で止まるまで待つ
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 20
            while loop.time() < deadline:
                if host in page.url and "Shibboleth.sso" not in page.url:
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=5_000)
                    except Exception:
                        pass
                    if host in page.url and "Shibboleth.sso" not in page.url:
                        return page
                try:
                    if "secioss" in page.url and await page.locator(
                        "#username_input:visible, input[type='password']:visible"
                    ).count():
                        break
                except Exception:
                    pass  # SAML の転送中は画面を読めないことがあるので、次の確認まで待つ
                await asyncio.sleep(0.1)
            if attempt == 0:
                await self._goto_top(for_menu=True, force=True)  # Ku-Port 経由で SECIOSS にログインする
        raise LoginRequired(f"{host} に統合認証でログインできませんでした(現在: {page.url})。" + manual_login_instructions())

    async def _logged_out(self) -> bool:
        if not self._page or self._page.is_closed():
            return False
        try:
            return LOGGED_OUT_TEXT in await self._page.content()
        except Exception:
            return False

    # ------------------------------------------------------------------ フォーム操作の補助

    async def _select(self, page: Page, select_id: str, label: str, _retry: int = 0) -> str:
        """PrimeFaces のプルダウン(隠し select)で、表示文字が label の選択肢を選ぶ。全角/半角括弧と空白の違いは無視する。"""
        result = await page.evaluate(
            """([id, label]) => {
                const norm = t => t.replace(/（/g, '(').replace(/）/g, ')').replace(/[\\s\\u3000]/g, '');
                const s = document.getElementById(id);
                if (!s) return {status: 'no-select'};
                const opts = [...s.options];
                const o = opts.find(o => norm(o.textContent) === norm(label));
                if (!o) return {status: 'no-option', options: opts.slice(-8).map(o => o.textContent.trim())};
                s.value = o.value;
                s.dispatchEvent(new Event('change', {bubbles: true}));
                return {status: 'ok', text: o.textContent.trim()};
            }""",
            [select_id, label],
        )
        if result["status"] == "no-select":
            raise PortalError(f"選択欄 {select_id} が見つかりません。画面構成が変わった可能性があります。")
        if result["status"] != "ok":
            raise PortalError(f"「{label}」は選べません。選択肢の例: {', '.join(result['options'])}")
        await asyncio.sleep(0.1)
        await self._wait_ajax_idle(page, 5_000)
        # 直前の Ajax でフォームが書き換わり既定値に戻ることがあるので、値が残っているか確認して必要なら選び直す
        current = await page.evaluate(
            "id => { const s = document.getElementById(id); return s ? s.options[s.selectedIndex]?.textContent.trim() : null; }",
            select_id,
        )
        if current != result["text"]:
            if _retry >= 2:
                raise PortalError(f"「{label}」を選択しても既定値に戻されてしまいます(現在: {current})。")
            return await self._select(page, select_id, label, _retry + 1)
        return result["text"]

    async def _fill(self, page: Page, input_id: str, value: str) -> None:
        box = page.locator(f"[id='{input_id}']")
        if await box.input_value() == value:
            return  # 同じ値なら触らない(change で Ajax が走りフォームが書き換わるのを避ける)
        await box.fill(value)
        await box.dispatch_event("change")
        # change で Ajax が走りフォームが書き換わることがあるので、落ち着くまで待つ
        await asyncio.sleep(0.1)
        await self._wait_ajax_idle(page, 5_000)

    async def _fill_year(self, page: Page, input_id: str, year: int) -> None:
        """年度の欄(PrimeFaces の Spinner)に、キー入力で入れる。Spinner は打鍵のときに値を覚え、欄を離れると
        覚えている値に書き戻すので、_fill のように値だけを書き換えると、検索するときに元の年度に戻ってしまう。"""
        box = page.locator(f"[id='{input_id}']")
        if await box.input_value() == str(year):
            return
        await box.select_text()
        await box.press_sequentially(str(year))
        await box.press("Tab")
        await asyncio.sleep(0.2)  # change の Ajax は 0.1 秒遅れて始まる
        await self._wait_ajax_idle(page, 5_000)
        await self._check_year(page, input_id, year)

    async def _check_year(self, page: Page, input_id: str, year: int) -> None:
        """年度の欄が year のままか(違う年度の内容を、頼まれた年度のものとして返さないため)。"""
        shown = await page.locator(f"[id='{input_id}']").input_value()
        if shown != str(year):
            raise PortalError(f"年度を {year} にできませんでした(画面の年度: {shown or '空'})。指定できない年度の可能性があります。")

    async def _submit(self, page: Page, button_id: str) -> str:
        """検索・表示ボタンを押し、Ajax の応答と画面の書き換えを待って HTML を返す。"""
        button = page.locator(f"[id='{button_id}']")
        try:
            async with page.expect_response(
                lambda r: r.request.method == "POST" and ".xhtml" in r.url, timeout=NAV_TIMEOUT_MS
            ):
                await button.click()
        except Exception:
            # 応答を取りこぼしても、書き換えが落ち着けば結果は読める
            pass
        await asyncio.sleep(0.05)
        await self._wait_ajax_idle(page, 8_000)
        html = await self._content(page)
        if LOGGED_OUT_TEXT in html:
            raise SessionLost("ポータルから自動ログアウトされました。")
        return html

    # ------------------------------------------------------------------ 公開 API(すべて HTML を返す)

    async def top(self) -> str:
        async def op():
            return await self._content(await self._goto_top())
        return await self._run(op)

    def _remember_timetable_state(self, html: str, page_url: str) -> dict | None:
        state = _extract_timetable_state(html, page_url)
        # 授業のない時間割に切り替えたときは、前の画面のフォームを使わないように忘れる
        self._timetable_state = None if state is None else (getattr(self, "_started_at", 0.0), state)
        return state

    async def timetable(self, year: int | None = None, term: str | None = None) -> str:
        """学生時間割表。year(例: 2026)・term(例: 前期(1Q)/後期(4Q)/すべて対象)を指定すると切り替えて表示する。"""
        async def op():
            page = await self._open_menu("学生時間割表", "Kmd008")
            if year is None and term is None:
                html = await self._content(page)
            else:
                if year is not None:
                    await self._fill_year(page, "funcForm:nendo_input", year)
                if term is not None:
                    await self._select(page, "funcForm:gakki_input", term)
                html = await self._submit(page, "funcForm:search")
                if year is not None:
                    await self._check_year(page, "funcForm:nendo_input", year)
            self._remember_timetable_state(html, page.url)
            return html
        return await self._run(op)

    async def _grades_step(self, code: str, page: Page | None = None) -> Page:
        """成績メニュー(ウィザード形式: はじめに → 授業評価回答 → 授業評価結果照会 → 成績照会)を、
        画面 code が出るまで右上の「＞」で進める。page を渡すと、メニューを開き直さずにその画面から進める。"""
        if page is None:
            page = await self._open_menu("成績メニュー", "Pkx005")
        for _ in range(6):
            html = await self._content(page)
            if f"[{code}]" in html:
                return page
            before = SCREEN_CODE_RE.search(html)
            forward = page.locator(".transition-forward button").first
            if not await forward.count() or not await forward.is_enabled():
                raise PortalError(f"成績メニューを先に進めません(現在: {before.group(1) if before else '不明'})。")
            await forward.click()
            # 画面コードが変わるまで待つ
            loop = asyncio.get_running_loop()
            deadline = loop.time() + NAV_TIMEOUT_MS / 1000
            before_code = before.group(1) if before else ""
            moved = False
            while loop.time() < deadline:
                try:
                    res = await page.evaluate(
                        r"""([prev, lo]) => {
                            const t = document.documentElement ? document.documentElement.textContent : '';
                            if (t.includes(lo)) return 'OUT';
                            const m = t.match(/\[([A-Z][a-z]{2}\d{3})\]/);
                            return m && m[1] !== prev ? m[1] : '';
                        }""",
                        [before_code, LOGGED_OUT_TEXT],
                    )
                except Exception:
                    res = ""
                if res == "OUT":
                    raise SessionLost("ポータルから自動ログアウトされました。")
                if res:
                    moved = True
                    break
                await asyncio.sleep(0.1)
            if not moved:
                raise PortalError(f"成績メニューの「＞」を押しても画面が変わりませんでした(目的: {code})。")
            await self._wait_ajax_idle(page, 5_000)
        raise PortalError(f"成績メニューの画面 {code} までたどり着けませんでした。")

    async def grades(self) -> str:
        async def op():
            return await self._content(await self._grades_step("Kmg006"))
        return await self._run(op)

    async def course_eval_pending(self) -> str:
        """授業評価回答(Kmd011)。回答期間中の授業アンケートの一覧。"""
        async def op():
            return await self._content(await self._grades_step("Kmd011"))
        return await self._run(op)

    async def course_eval_results(self) -> str:
        """授業評価結果照会(Kmd012)の一覧。"""
        async def op():
            return await self._content(await self._grades_step("Kmd012"))
        return await self._run(op)

    async def course_evals(self) -> tuple[str, str]:
        """授業評価回答(Kmd011)と授業評価結果照会(Kmd012)の HTML。成績メニューを1回たどって両方を読む。"""
        async def op():
            page = await self._grades_step("Kmd011")
            pending = await self._content(page)
            return pending, await self._content(await self._grades_step("Kmd012", page))
        return await self._run(op)

    async def course_eval_detail(self, course_code: str, survey: str | None = None) -> tuple[str, list[dict]]:
        """授業評価結果照会で授業 course_code の集計結果を開き、HTML と設問ごとのグラフの値を返す。
        survey(例: 3Q)を指定するとそのアンケートの中から探す。省略時は一覧でいちばん上(新しい)ものの中から。"""
        async def op():
            page = await self._grades_step("Kmd012")
            sections = page.locator("h3.ui-accordion-header")
            link = None
            for i in range(await sections.count()):
                header = sections.nth(i)
                # 一覧の名前は空白を半角にしてあるが、画面の見出しは全角空白なので、空白を除いて比べる
                if survey and re.sub(r"\s+", "", survey) not in re.sub(r"\s+", "", await header.inner_text()):
                    continue
                content = header.locator("xpath=following-sibling::*[contains(@class,'ui-accordion-content')][1]")
                candidate = content.locator("a").filter(
                    has_text=re.compile(rf"^\s*{re.escape(course_code)}(?![0-9A-Za-z])")
                )
                if await candidate.count():
                    link = candidate.first
                    # 閉じている(過去の学期の)欄は、見出しを押して開いてから押す
                    if not await link.is_visible():
                        await header.click()
                        await link.wait_for(state="visible", timeout=10_000)
                    break
            if link is None:
                raise PortalError(
                    f"授業評価結果に授業 {course_code}" + (f"(アンケート「{survey}」)" if survey else "")
                    + " が見つかりません。get_course_evaluations の一覧の code と survey を使ってください。"
                )
            await link.click()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + NAV_TIMEOUT_MS / 1000
            charts: list[dict] = []
            script = """() => Object.values((window.PrimeFaces && PrimeFaces.widgets) || {})
                .filter(w => w && w.cfg && Array.isArray(w.cfg.data) && Array.isArray(w.cfg.ticks))
                .map(w => ({id: w.cfg.id, ticks: w.cfg.ticks, data: w.cfg.data[0] || []}))"""
            while loop.time() < deadline:
                html = await self._content(page)
                if LOGGED_OUT_TEXT in html:
                    raise SessionLost("ポータルから自動ログアウトされました。")
                if "回答率" in html and "集計結果" in html:
                    charts = await page.evaluate(script)
                    if charts:
                        break
                await asyncio.sleep(0.5)
            else:
                raise PortalError("授業アンケートの集計結果を表示できませんでした。")
            await self._wait_ajax_idle(page, 5_000)
            charts = await page.evaluate(script) or charts  # 描画が終わってから取り直す(グラフの取りこぼし防止)
            return await self._content(page), charts
        return await self._run(op)

    async def simple_screen(self, label: str, code: str) -> str:
        """上部メニューの label を開いた画面 code の HTML(アンケート回答・Web申請状況確認・学籍情報照会など)。"""
        async def op():
            page = await self._open_menu(label, code)
            await self._wait_ajax_idle(page, 5_000)
            return await self._content(page)
        return await self._run(op)

    async def attendance(self, term: str | None = None) -> str:
        """学生出欠状況確認。term は「2026年度 前期(1Q)」の形式。省略時は画面の既定(今学期)。"""
        async def op():
            page = await self._open_menu("学生出欠状況確認", "Atb005")
            if term:
                await self._select(page, "funcForm:kaikoNendoGakki_input", term)
            return await self._submit(page, "funcForm:btnHyoji")
        return await self._run(op)

    # ---- 掲示板

    @staticmethod
    def _exact(text: str) -> re.Pattern:
        # 画面上の件名は全角空白や連続空白を含むことがあり、解析結果(空白を1つに詰めたもの)と一致しない。
        # そのため空白部分は種類・個数を問わず一致させる
        tokens = text.split()
        return re.compile(r"^\s*" + r"\s+".join(re.escape(t) for t in tokens) + r"\s*$")

    async def _bulletin_page(self, tab: str, keyword: str | None = None) -> Page:
        page = await self._open_menu("掲示板", "Bsd007")
        if keyword:
            # キーワードは件名・差出人・本文が対象。検索後もタブ構成はそのまま
            await self._fill(page, "funcForm:keyword", keyword)
            await self._submit(page, "funcForm:search")
        tab_li = page.locator("li[role='tab']").filter(has=page.locator("a", has_text=self._exact(tab)))
        if not await tab_li.count():
            raise PortalError(f"掲示板にタブ「{tab}」がありません。")
        if await tab_li.first.get_attribute("aria-selected") != "true":
            await tab_li.first.locator("a").click()
            await page.locator("li[role='tab'][aria-selected='true']").filter(
                has=page.locator("a", has_text=self._exact(tab))
            ).wait_for()
            await self._wait_ajax_idle(page, 5_000)
            if LOGGED_OUT_TEXT in await self._content(page):
                raise SessionLost("ポータルから自動ログアウトされました。")
        return page

    async def _show_all(self, page: Page, group: str | None) -> None:
        """選択中タブで「すべて表示する」を押し、掲示が増えるまで待つ。グループタブでは group のカテゴリだけ展開する。"""
        panel = page.locator(".ui-tabs-panel[aria-hidden='false']")
        scope = panel
        if group:
            # グループタブはアコーディオン。見出し(h3)の直後の中身(div)にそのカテゴリの一覧とボタンがある
            header = panel.locator("h3.ui-accordion-header").filter(has_text=group.strip())
            if not await header.count():
                raise PortalError(f"掲示板にカテゴリ「{group}」がありません。")
            scope = header.first.locator("xpath=following-sibling::div[1]")
        button = scope.locator(f"button[title='{SHOW_ALL_TITLE}']")
        if not await button.count():
            return  # 件数が少なくボタンがない(または非表示) = すでに全件表示されている
        links = panel.locator("a.ui-commandlink")
        before = await links.count()
        # ボタンは画面外・重なりで普通のクリックが失敗することがあるので、クリックイベントを直接送る
        await button.first.dispatch_event("click")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + NAV_TIMEOUT_MS / 1000
        while loop.time() < deadline:
            await asyncio.sleep(0.2)
            if LOGGED_OUT_TEXT in await self._content(page):
                raise SessionLost("ポータルから自動ログアウトされました。")
            try:
                # フォーム全体の書き換え中はタブも一覧も一時的に消えるので、タブが戻るまでは判定しない
                if not await page.locator("li[role='tab'][aria-selected='true']").count():
                    continue
                # 全件表示になるとボタンが消える(非表示になる)。掲示が増えたことでも判定する
                if await links.count() > before:
                    break
                if not await button.count() or not await button.first.is_visible():
                    break
            except Exception:
                pass  # 一覧の書き換え中
        await self._wait_ajax_idle(page, 5_000)

    async def bulletins(
        self, tab: str = "グループ", show_all: bool = False, group: str | None = None, keyword: str | None = None
    ) -> str:
        async def op():
            page = await self._bulletin_page(tab, keyword)
            if show_all:
                await self._show_all(page, group)
            return await self._content(page)
        return await self._run(op)

    async def _find_bulletin(self, page: Page, title: str, tab: str, nth: int, show_all: bool,
                             group: str | None, keyword: str | None):
        """件名が title の nth 番目の掲示リンクを返す。最初の表示になければ「すべて表示する」を押して探し直す。"""
        if show_all:
            await self._show_all(page, group)
        panel = page.locator(".ui-tabs-panel[aria-hidden='false']")
        links = panel.locator("a.ui-commandlink").filter(has_text=self._exact(title))
        if await links.count() <= nth and not show_all:
            # 古い掲示は最初の十数件に入っていないので、すべて表示してから探し直す
            if tab == "グループ" and not group:
                # カテゴリが分からないときは、全掲示が並ぶ「全表示」タブを全件展開して探す
                page = await self._bulletin_page("全表示", keyword)
                await self._show_all(page, None)
                panel = page.locator(".ui-tabs-panel[aria-hidden='false']")
                links = panel.locator("a.ui-commandlink").filter(has_text=self._exact(title))
            else:
                await self._show_all(page, group)
        count = await links.count()
        if count == 0:
            raise PortalError(f"タブ「{tab}」に件名「{title}」の掲示が見つかりません。")
        if nth >= count:
            raise PortalError(f"件名「{title}」は {count} 件しかありません(nth={nth})。")
        return page, links.nth(nth)

    async def bulletin_detail(
        self, title: str, tab: str = "グループ", nth: int = 0, show_all: bool = False,
        group: str | None = None, keyword: str | None = None,
        attachments: bool = True, download_dir: Path | None = None,
    ) -> dict:
        """掲示を開いて {"detail": 本文ダイアログの HTML, "files": 添付一覧の HTML or None, "saved": [保存したファイル]} を返す。

        attachments=True なら「添付資料を確認」があるときに添付一覧も開く。download_dir を渡すと添付を全部保存する。
        開いた掲示はポータル上で既読になる。
        """
        async def op():
            page = await self._bulletin_page(tab, keyword)
            page, link = await self._find_bulletin(page, title, tab, nth, show_all, group, keyword)
            await link.click()
            dialog = page.locator("[id='bsd00702:dialog'][aria-hidden='false']")
            await dialog.wait_for(state="visible")
            await self._wait_ajax_idle(page, 5_000)
            result = {"detail": await self._content(page), "files": None, "saved": []}
            attach = dialog.locator(f"button[title='{ATTACH_TITLE}']")
            if (attachments or download_dir) and await attach.count():
                await attach.first.click()
                files = page.locator("[id='pkx02201:dialog'][aria-hidden='false']")
                await files.wait_for(state="visible")
                await self._wait_ajax_idle(page, 5_000)
                result["files"] = await self._content(page)
                if download_dir:
                    result["saved"] = await self._download_all(page, files, download_dir)
            return result
        return await self._run(op)

    async def _download_all(self, page: Page, files, download_dir: Path) -> list[str]:
        """ファイル一覧ダイアログの各行のダウンロードボタンを押して保存し、保存先のパスを返す。"""
        download_dir.mkdir(parents=True, exist_ok=True)
        saved = []
        rows = files.locator(".tableDownloadRow")
        for i in range(await rows.count()):
            button = rows.nth(i).locator("button:has(.fa-download)")
            if not await button.count():
                continue
            async with page.expect_download(timeout=NAV_TIMEOUT_MS) as info:
                await button.first.click()
            download = await info.value
            name = fit_name(re.sub(r'[\\/:*?"<>|]', "_", download.suggested_filename)) or f"attachment_{i}"
            path = download_dir / name
            stem, suffix, k = path.stem, path.suffix, 1
            while path.exists():  # 同名ファイルは上書きせず連番を付ける
                path = download_dir / f"{stem}_{k}{suffix}"
                k += 1
            await download.save_as(str(path))
            saved.append(str(path))
        return saved

    # ---- シラバス

    async def _syllabus_via_direct_post(self, page: Page, code: str) -> str | None:
        """控えた時間割フォーム状態を使い、JSF 部分 POST でシラバスダイアログを直接取得する(約 0.3 秒)。"""
        cached = getattr(self, "_timetable_state", None)
        if not cached or cached[0] != getattr(self, "_started_at", 0.0):
            return None
        state = cached[1]
        btn_id = state["buttons"].get(code)
        if not btn_id:
            return None
        strip_keys = {
            "javax.faces.partial.ajax", "javax.faces.source",
            "javax.faces.partial.execute", "javax.faces.partial.render", btn_id,
        }
        body_fields = [(k, v) for k, v in state["fields"] if k not in strip_keys]
        body_fields.extend([
            ("javax.faces.partial.ajax", "true"),
            ("javax.faces.source", btn_id),
            ("javax.faces.partial.execute", btn_id),
            ("javax.faces.partial.render", "@none"),
            (btn_id, btn_id),
        ])
        resp = await page.context.request.post(
            state["action"],
            data=urlencode(body_fields),
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Faces-Request": "partial/ajax",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=NAV_TIMEOUT_MS,
        )
        if resp.status != 200:
            self._timetable_state = None
            return None
        xml_text = await resp.text()
        if LOGGED_OUT_TEXT in xml_text:
            self._timetable_state = None
            raise SessionLost("ポータルから自動ログアウトされました。")
        updates = _parse_partial_updates(xml_text)
        state["fields"] = _merge_partial_fields(state["fields"], updates)
        panel = next((c for uid, c in updates if uid == "pkx02301:dialogPanel"), "")
        return _wrap_syllabus_panel(panel) if panel.strip() else None

    async def syllabus(self, course_code: str, name: str | None = None, year: int | None = None) -> str:
        """授業コード(例: A1234567)のシラバスを開いた HTML を返す。

        まず控えた時間割フォームへの直接 AJAX POST(高速)を試し、なければ時間割画面・シラバス検索にフォールバックする。
        year を指定したときは、時間割がその年度のものである場合だけ時間割から開く(同じ授業コードでも年度で内容が違うため)。
        """
        code = course_code.strip()

        def year_matches(state: dict | None) -> bool:
            return year is None or (state or {}).get("year") == year

        async def from_timetable():
            page = await self._start()
            if not (await self._is_portal(page) and await self._has_screen(page, "Kmd008") and not await self._logged_out()):
                page = await self._open_menu("学生時間割表", "Kmd008")
            state = self._remember_timetable_state(await self._content(page), page.url)
            if not year_matches(state):
                return None
            try:
                direct = await self._syllabus_via_direct_post(page, code)
                if direct:
                    return direct
            except (SessionLost, LoginRequired):
                raise
            except Exception:
                self._timetable_state = None
            cell = page.locator("div.jugyo-info").filter(has_text=code)
            if not await cell.count():
                return None
            button = cell.first.locator("button[title='シラバス照会画面を表示します。']")
            return await self._open_dialog(page, button.first, "pkx02301:dialog")

        async def from_search():
            # 「授業科目」欄は授業コードでは引けないので、授業名があればそれで、なければキーワード欄で検索する
            if name:
                page = await self._syllabus_search_page(name=name, year=year, term="すべて対象")
            else:
                page = await self._syllabus_search_page(keyword=code, year=year, term="すべて対象")
            link = page.locator("a").filter(has_text=re.compile(rf"^\s*{re.escape(code)}\b"))
            if not await link.count():
                hint = "" if name else " 授業名(name)も指定すると見つかりやすくなります。"
                raise PortalError(f"授業コード {code} のシラバスが見つかりません。{hint}")
            return await self._open_dialog(page, link.first, "pkx02301:dialog")

        async def op():
            cached = getattr(self, "_timetable_state", None)
            in_timetable = cached is not None and year_matches(cached[1])
            try:
                if in_timetable:
                    page = await self._start()
                    direct = await self._syllabus_via_direct_post(page, code)
                    if direct:
                        return direct
            except (SessionLost, LoginRequired):
                raise
            except Exception:
                self._timetable_state = None
            # 時間割の画面は今年度のものが開くので、ほかの年度を指定されたときは開かずに検索する
            if in_timetable or year is None or year == _academic_year_now():
                return await from_timetable() or await from_search()
            return await from_search()
        return await self._run(op)

    async def _syllabus_search_page(
        self, name: str | None = None, teacher: str | None = None, keyword: str | None = None,
        year: int | None = None, term: str | None = None,
    ) -> Page:
        page = await self._open_menu("シラバス照会", "Kmh006")
        if name:
            await self._fill(page, "funcForm:jugyoKamoku", name)
        if teacher:
            await self._fill(page, "funcForm:tantoKyoin", teacher)
        if keyword:
            await self._fill(page, "funcForm:keyword", keyword)
        if year is not None:
            await self._fill_year(page, "funcForm:kaikoNendo_input", year)
        if term:
            await self._select(page, "funcForm:kaikoGakki_input", term)
        await self._submit(page, "funcForm:search")
        if year is not None:
            await self._check_year(page, "funcForm:kaikoNendo_input", year)
        return page

    async def syllabus_search(
        self, name: str | None = None, teacher: str | None = None, keyword: str | None = None,
        year: int | None = None, term: str | None = None,
    ) -> str:
        """シラバス検索の結果一覧の HTML。term は「前期(1Q)」「後期(4Q)」「すべて対象」など(省略時は画面の既定=今学期)。"""
        async def op():
            page = await self._syllabus_search_page(name, teacher, keyword, year, term)
            return await self._content(page)
        return await self._run(op)

    # ------------------------------------------------------------------ 教室利用状況(空き教室)

    async def _select_like(self, page: Page, select_id: str, query: str) -> str:
        """プルダウンから、query に一致する選択肢を1つ選ぶ。全角/半角・空白の違いは無視し、部分一致も許す。"""
        options = await page.evaluate(
            "id => { const s = document.getElementById(id); return s ? [...s.options].map(o => o.textContent.trim()) : null; }",
            select_id,
        )
        if options is None:
            raise PortalError(f"選択欄 {select_id} が見つかりません。画面構成が変わった可能性があります。")

        def norm(text: str) -> str:
            return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))

        wanted = norm(query)
        choices = [o for o in options if o and norm(o) != norm("すべて対象")]
        matches = [o for o in choices if norm(o) == wanted] or [o for o in choices if wanted and wanted in norm(o)]
        if len(matches) != 1:
            problem = "に一致する選択肢がありません" if not matches else "に一致する選択肢が複数あります"
            raise PortalError(f"「{query}」{problem}。選択肢: {', '.join(choices)}")
        return await self._select(page, select_id, matches[0])

    async def room_usage(
        self, date: str, campus: str | None = None, building: str | None = None, floor: str | None = None,
    ) -> str:
        """教室利用状況(Ksa008)を指定日・場所で検索した結果の HTML。date は YYYY/MM/DD。"""
        async def op():
            page = await self._open_menu("教室利用状況", "Ksa008")
            # ポータルは前回の検索条件(建物や「空き教室を検索する」)を覚えているので、先に全部消す。
            # 画面上の文字「クリア」で探す(ボタンの ID は自動採番で変わる)
            clear = page.locator("form[id='funcForm'] button").filter(has_text=re.compile(r"^\s*クリア\s*$"))
            if not await clear.count():
                raise PortalError("「クリア」ボタンが見つかりません。ポータルの画面構成が変わった可能性があります。")
            await clear.first.click()
            await asyncio.sleep(0.15)
            await self._wait_ajax_idle(page, 8_000)
            # 授業のほか、予約種別が非表示だと予約済みの教室が空きに見えるので、4種類とも表示対象にする
            for index in range(4):
                box = page.locator(f"[id='funcForm:hyojiTaisho:{index}']")
                if not await box.is_checked():
                    await box.locator("xpath=ancestor::div[contains(@class,'ui-chkbox')][1]").locator(
                        ".ui-chkbox-box"
                    ).click()
                    await self._wait_ajax_idle(page, 5_000)
            await self._fill(page, "funcForm:targetDateFrom:targetDateFrom_input", date)
            await self._fill(page, "funcForm:targetDateTo:targetDateTo_input", date)
            # 建物の選択肢はキャンパスで、階は建物で変わるので、上から順に選ぶ
            if campus:
                await self._select_like(page, "funcForm:campus_input", campus)
            if building:
                await self._select_like(page, "funcForm:building_input", building)
            if floor:
                await self._select_like(page, "funcForm:kai_input", floor)
            return await self._submit(page, "funcForm:search")
        return await self._run(op)
