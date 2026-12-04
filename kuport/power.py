"""キャンパスの電力使用状況(www.sc.kogakuin.ac.jp/power/、統合認証が必要)。

数値のデータは公開されておらず、ページにあるのはグラフの画像(PNG)だけなので、画像をそのまま返す。
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from .portal import Portal, PortalError

POWER_URL = "https://www.sc.kogakuin.ac.jp/power/"
HOST = "www.sc.kogakuin.ac.jp"
# 画像のファイル名の頭 → キャンパス
CAMPUSES = {"新宿": "SHINJUKU", "八王子": "HACHIOJI", "附属中高": "CHUKO"}


async def power_images(portal: Portal, campuses: list[str]) -> tuple[str | None, list[tuple[str, bytes]], list[str]]:
    """(更新日時(月/日/年), [(説明, PNG のバイト列)], 取れなかったグラフ)。現在の電力と推移(2日分)のグラフ。"""
    async def op():
        page = await portal.open_sso(POWER_URL, HOST)
        html = await portal._content(page)
        visible = re.sub(r"<!--.*?-->", "", html, flags=re.S)  # コメントアウトされた(停止中の)画像は除く
        updated = re.search(r"(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}:\d{2})\s*updated", visible)
        sources = re.findall(r"""<img[^>]+src=["']([^"']+\.png(?:\?[^"']*)?)["']""", visible, flags=re.I)
        images = []
        missing = []
        failed = []
        for campus in campuses:
            prefix = CAMPUSES[campus]
            for kind, label in (("CURRENT-DATA", "現在の電力"), ("DAILY", "電力の推移(2日分)")):
                name = next((s for s in sources if s.split("?")[0].upper().endswith(f"{prefix}-{kind}.PNG")), None)
                where = campus if campus == "附属中高" else f"{campus}キャンパス"
                if name is None:
                    missing.append(f"{where} {label}")  # メンテナンス中などで画像がないことがある
                    continue
                try:
                    res = await page.context.request.get(urljoin(page.url, name), timeout=30_000)
                    ok = res.status == 200 and (res.headers.get("content-type") or "").startswith("image/png")
                    body = await res.body() if ok else b""
                except Exception:
                    ok, body = False, b""
                if ok and body:
                    images.append((f"{where} {label}", body))
                else:
                    failed.append(f"{where} {label}")
        if not images:
            reasons = []
            if missing:
                reasons.append("ページに画像がありません(停止中・メンテナンス中のようです): " + " / ".join(missing))
            if failed:
                reasons.append("画像の取得に失敗しました: " + " / ".join(failed))
            raise PortalError("電力使用状況のグラフを取得できませんでした。" + "。".join(reasons))
        missing = missing + [f"{m}(取得失敗)" for m in failed]
        return (updated.group(1) if updated else None), images, missing
    return await portal._run(op)
