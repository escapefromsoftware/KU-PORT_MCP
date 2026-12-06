"""Ku-Port(工学院大学 学生ポータル)の MCP サーバー。

起動: .venv\\Scripts\\python.exe server.py   (stdio で MCP クライアントとつなぐ)
ブラウザ操作は kuport/portal.py、HTML の解析は kuport/parsers.py が担当する。
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date as Date, datetime, timedelta
from typing import Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from kuport import handbook
from kuport import library as lib
from kuport import lms as lmsmod
from kuport import mail as mailmod
from kuport import parsers
from kuport import power
from kuport import webprint as wp
from kuport.portal import ROOT, LoginRequired, Portal
from kuport.yoyaku import LSC_METHODS, LSC_NOTE_MAX, Reservations, norm_time, now_jst

portal = Portal()
yoyaku = Reservations(portal)
library = lib.Library(portal)
webprint = wp.WebPrint(portal)
mail = mailmod.Mail(portal)
lms = lmsmod.Lms(portal)

BulletinTab = Literal["全表示", "授業", "時間割変更", "未読", "新着", "重要", "既読", "申込", "フラグつき", "グループ"]
DAYS = "月火水木金土"
DOWNLOAD_DIR = ROOT / "downloads"
# ポータルを読むだけのツールの印(クライアントが承認の要否を判断するのに使う)
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
# 予約(取り消せる)と取消(元に戻せない)の印
BOOKING = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
# 取り消せず、費用がかかることもある申込
IRREVERSIBLE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
# 読むだけだが、既読/未読の状態に触れることがある
MAIL_READ = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
CANCELLING = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

BusRoute = Literal["八王子→新宿", "新宿→八王子"]
Campus = Literal["新宿", "八王子"]

# ------------------------------------------------------------------ 予約・取消の2段階確認
# 予約・取消のツールは、confirm_token なしで呼ぶと確定直前まで進めて内容と confirm_token を返す。
# 利用者の了承を得たら、同じ引数に confirm_token を付けて呼び直すと確定する(10分有効・1回限り)。
CONFIRM_TTL_S = 600
# confirm_token → (引数のキー, 期限, 確認時に決まった値)。確認時に決まった値(取り消す予約の中身・申し込む所蔵など)は
# 確定時にそのまま使い、確認から確定までの間に画面が変わっても別の対象を操作しないようにする
_pending: dict[str, tuple[str, float, Any]] = {}
# 確定した内容(キー → 確定した時刻)。同じ内容を続けて確定しないよう、しばらく覚えておく
_committed: dict[str, float] = {}


def _confirm_key(kind: str, **args: Any) -> str:
    return json.dumps([kind, args], ensure_ascii=False, sort_keys=True, default=str)


def _recently_committed(key: str) -> bool:
    now = time.monotonic()
    for k in [k for k, at in _committed.items() if now - at > CONFIRM_TTL_S]:
        del _committed[k]
    return key in _committed


def _issue_token(key: str, pinned: Any = None) -> str:
    now = time.monotonic()
    if _recently_committed(key):
        raise ToolError(
            f"同じ内容をさきほど確定しています。二重の申込・取消を防ぐため、{CONFIRM_TTL_S // 60} 分間は同じ内容で確定できません。"
            "結果は照会のツールで確認してください。"
        )
    # 期限切れと、同じ内容の古いトークンは消す(確認を2回呼んでも、確定できるのは最後の1つだけ)
    for token in [t for t, (k, exp, _) in _pending.items() if exp < now or k == key]:
        del _pending[token]
    token = secrets.token_hex(4)
    _pending[token] = (key, now + CONFIRM_TTL_S, pinned)
    return token


def _redeem_token(token: str, key: str) -> Any:
    entry = _pending.get(token.strip())
    if _recently_committed(key):
        raise ToolError("同じ内容をさきほど確定しています。二重に確定しないよう、照会のツールで結果を確認してください。")
    if entry is None or entry[1] < time.monotonic() or entry[0] != key:
