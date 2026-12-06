"""Ku-LMS(study.ns.kogakuin.ac.jp、富士通の学習管理システム)の課題一覧・お知らせの取得と解析。

- Ku-LMS も統合認証(SECIOSS)の SAML でログインする。Ku-Port と同じブラウザ・プロファイルを使い、
  Portal.open_sso で開いたあと、Ku-LMS 自身のログイン画面([ログイン] ボタン)を押して SAML に進む。
- 画面の URL には ";SID=..." のセッション ID が付き、各画面はこの SID を付けて開く。
- 画面の操作(Lms)と HTML の解析(parse_*)をこのファイルにまとめている。
- 課題一覧は Ku-LMS の「課題一覧」画面(既定の条件: レポート/テスト/アンケート、実施済を除く)をそのまま読む。
  画面の読み方は KLPF(https://github.com/SAYUTIM/KLPF、MIT License)の課題リストアップ機能を参考にした。
- 講義の画面(授業別表示)から、授業ごとの説明文(URL を含む)と教材(資料・レポートなど)を読む。
  資料の中身は「外部資料」(URL)か、Ku-LMS に置かれたファイルで、ファイルは KLPF の教材一括オープン機能と同じ
  /lms/srcsSrcl/downloadFile などにフォームを送って取り出す。
- レポートの提出は、提出画面のフォーム(rptc_form)に回答・ファイル・コメントを入れて送る。テスト・アンケートは
  開くと実施が始まることがあるので、このファイルでは開かない。
"""

from __future__ import annotations

import asyncio
import mimetypes
import re
from datetime import datetime, timedelta
from pathlib import Path
import os
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, Tag
from playwright.async_api import Page

from .gdrive import Drive, download_name, is_drive_url, safe_name, save_bytes
from .portal import NAV_TIMEOUT_MS, ROOT, LoginRequired, Portal, PortalError, manual_login_instructions
from .webprint import fingerprint_bytes

HOST = "study.ns.kogakuin.ac.jp"
BASE = f"https://{HOST}"
TOP_URL = f"{BASE}/lms/"
SID_RE = re.compile(r";SID=(\w+)")
# 課題一覧で、学習支援センターの「講義」(数学・英語・物理の自習用テストが大量にある)を見分ける
LEARNING_SUPPORT = "学習支援センター"
NOTICE_LIMITS = (10, 20, 50, 100, 300, 1000)
# 教材種別のコード(kyozaiTitleLink の2番目の引数)
MATERIAL_TYPES = {"01": "資料", "02": "レポート", "03": "テスト"}
OPENABLE_TYPES = ("01", "02")  # テスト・アンケートは開くと実施が始まることがあるので開かない
URL_RE = re.compile(r"https?://[^\s<>\"'（）()「」『』、，。]+")
REPORT_FILE_MAX = 20 * 1024 * 1024  # 提出ファイル1つあたり(画面の表示「20MBまで」)
REPORT_TOTAL_MAX = 100 * 1024 * 1024  # 合計(画面の表示「合計で100MBまで」)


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


def parse_lms_datetime(text: str) -> datetime | None:
    """「2026/12/06 (日) 23:59」→ datetime。「24:00」は翌日 0:00 として扱う。読めなければ None。"""
    m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})\D+?(\d{1,2}):(\d{2})", text or "")
    if not m:
        return None
    y, mo, d, h, mi = map(int, m.groups())
    extra = timedelta(days=h // 24)
    return datetime(y, mo, d, h % 24, mi) + extra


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
