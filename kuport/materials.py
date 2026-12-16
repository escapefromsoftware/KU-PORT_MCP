"""保存済みの教材(get_lms_material などで保存したファイル)の本文を検索する。

- 対象は PDF・Word・PowerPoint・Excel・テキスト。Word などは zip の中の XML から文字を取り出す(追加のライブラリは不要)。
- 抜き出した文字は downloads/material_index/ に1ファイルずつ保存し、元のファイルの大きさか更新日時が変わったら作り直す。
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from . import handbook
from .portal import ROOT, PortalError

INDEX_DIR = ROOT / "downloads" / "material_index"
INDEX_VERSION = 1
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".c", ".h", ".cpp", ".java", ".py", ".js", ".ts", ".html", ".css", ".sql", ".tex"}
SUFFIXES = {".pdf", ".docx", ".pptx", ".xlsx"} | TEXT_SUFFIXES
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_PART_BYTES = 50 * 1024 * 1024  # zip の中の1ファイルを展開した大きさの上限
MAX_XML_BYTES = 200 * 1024 * 1024  # 1つの文書から読む XML の合計の上限
MAX_TEXT_CHARS = 20_000_000  # 1つの文書から取り出す文字数の上限
CHUNK_CHARS = 1500  # ページの区切りがない文書は、この長さごとに分ける

# ------------------------------------------------------------------ 文字の抽出


class _Office(zipfile.ZipFile):
    """Office のファイル。同じ部品を何度も参照する細工をされていても、読んだ量の合計で止められるようにする。"""

    xml_bytes = 0


def _xml(archive: _Office, name: str):
    # read は file_size までしか展開しないので、ヘッダーの大きさが偽られていてもこの確認で足りる
    size = archive.getinfo(name).file_size
    archive.xml_bytes += size
    if size > MAX_PART_BYTES or archive.xml_bytes > MAX_XML_BYTES:
        raise ValueError(f"{name} が大きすぎます")
    data = archive.read(name)
    plain = data.replace(b"\0", b"")  # UTF-16 で書かれていても見つける
    if b"<!DOCTYPE" in plain or b"<!ENTITY" in plain:
        raise ValueError(f"{name} に想定外の宣言があります")
    return ElementTree.fromstring(data)


def _tag(node) -> str:
    return node.tag.rsplit("}", 1)[-1]


def _paragraphs(root) -> str:
    """Word・PowerPoint の本文。段落(p)ごとに改行する。"""
    lines = []
    for p in root.iter():
        if _tag(p) == "p":
            # 入れ子の段落(図形の中の文字など)は、その段落として別に読む
            parts, stack = [], list(p)[::-1]
            while stack:
                node = stack.pop()
                name = _tag(node)
                if name == "p":
                    continue
                if name == "t":
                    parts.append(node.text or "")
                elif name in ("tab", "br", "cr"):
                    parts.append(" ")
                stack.extend(list(node)[::-1])
            if line := "".join(parts).strip():
                lines.append(line)
    return "\n".join(lines)


def _rels(archive: _Office, part: str) -> dict[str, tuple[str, str]]:
    """part から参照しているファイル(ID → (種類, zip の中のパス))。"""
    folder, name = posixpath.split(part)
    path = f"{folder}/_rels/{name}.rels"
    if path not in archive.namelist():
        return {}
    out = {}
    for rel in _xml(archive, path):
        if rel.get("TargetMode") != "External":
            target = rel.get("Target") or ""
            full = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
            out[rel.get("Id")] = (rel.get("Type", "").rsplit("/", 1)[-1], full)
    return out


def _rel_id(node) -> str | None:
    return next((v for k, v in node.attrib.items() if k.endswith("}id")), None)


def _pptx(archive: _Office) -> list[str]:
    main = "ppt/presentation.xml"
    rels = _rels(archive, main)
    pages = []
    for node in _xml(archive, main).iter():
        if _tag(node) != "sldId":
            continue
        if _rel_id(node) not in rels:
            pages.append("")  # 後ろのスライドの番号がずれないように
            continue
        slide = rels[_rel_id(node)][1]
        text = _paragraphs(_xml(archive, slide))
        for kind, target in _rels(archive, slide).values():
            if kind == "notesSlide" and target in archive.namelist():
                text += "\n" + _paragraphs(_xml(archive, target))
        pages.append(text)
    return pages


def _cell_text(node) -> str:
    """セルの文字列(si・is)。ふりがな(rPh)は本文ではないので除く。"""
    runs = [n for n in node if _tag(n) in ("t", "r")]
    return "".join(t.text or "" for n in runs for t in ([n] if _tag(n) == "t" else n) if _tag(t) == "t")


def _xlsx(archive: _Office) -> list[str]:
    shared = []
    if "xl/sharedStrings.xml" in archive.namelist():
        shared = [_cell_text(si) for si in _xml(archive, "xl/sharedStrings.xml")]
    main = "xl/workbook.xml"
    rels = _rels(archive, main)
    pages = []
    total = 0
    for node in _xml(archive, main).iter():
        if _tag(node) != "sheet":
            continue
        rows = [node.get("name") or ""]
        if _rel_id(node) not in rels:
            pages.append(rows[0])
            continue
        for row in _xml(archive, rels[_rel_id(node)][1]).iter():
            if _tag(row) != "row":
                continue
            cells = []
            for c in row:
                value = next((n.text for n in c if _tag(n) == "v"), None)
                if c.get("t") == "s" and value is not None and value.isdigit() and int(value) < len(shared):
                    value = shared[int(value)]
                elif c.get("t") == "inlineStr":
                    value = "".join(_cell_text(n) for n in c if _tag(n) == "is")
                if value:
                    cells.append(value)
                    total += len(value)
                    if total > MAX_TEXT_CHARS:  # 長い共有文字列を何度も参照すると、元のファイルより大きくなる
                        raise ValueError("文字が多すぎます")
            if cells:
                rows.append("\t".join(cells))
        pages.append("\n".join(rows))
    return pages


def _chunks(text: str) -> list[str]:
    pages, current = [], ""
    for line in text.splitlines():
        if current and len(current) + len(line) > CHUNK_CHARS:
            pages.append(current)
            current = ""
        current += line + "\n"
    return pages + ([current] if current.strip() else [])


def extract(path: Path) -> list[str]:
    """ページ(スライド・シート・かたまり)ごとの文字。"""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return handbook._extract(path)
    if suffix in TEXT_SUFFIXES:
        data = path.read_bytes()
        utf16 = data[:2] in (b"\xff\xfe", b"\xfe\xff")  # Excel の「Unicode テキスト」など
        for encoding in ("utf-16",) if utf16 else ("utf-8-sig", "cp932"):
            try:
                return _chunks(data.decode(encoding))
            except UnicodeDecodeError:
                continue
        return _chunks(data.decode("utf-8", "replace"))
    with _Office(path) as archive:
        if suffix == ".pptx":
            return _pptx(archive)
        if suffix == ".xlsx":
            return _xlsx(archive)
        return _chunks(_paragraphs(_xml(archive, "word/document.xml")))


def _expected(ch: str) -> bool:
    """日本語・英語の教材に普通に出てくる文字か(英数字・ラテン・ギリシャ・記号・数式・かな・漢字・全角)。"""
    n = ord(ch)
    return (n < 0x250 and (n >= 0x20 or ch in "\t\n\r\f\v")) or 0x370 <= n < 0x400 or 0x2000 <= n < 0x2E00 \
        or 0x3000 <= n < 0xA000 or 0xF900 <= n < 0xFB00 or 0xFF00 <= n < 0xFFF0 or 0x1D400 <= n < 0x1D800 or n >= 0x1F000


def problem(pages: list[str]) -> str | None:
    """検索しても見つからないおそれがある理由(問題なければ None)。"""
    text = "".join("".join(pages).split())
    if not text:
        return "文字を取り出せない(画像だけの PDF・暗号化など)"
    if sum(not _expected(ch) for ch in text) > len(text) * 0.1:
        return "文字化けしている(PDF の文字の情報が足りない)"
    if len(pages) >= 2 and len(text) < 40 * len(pages):
        return "文字がほとんどない(内容が画像の可能性)"
    return None


def unit(path: Path) -> str:
    """page の数え方の名前。"""
    return {".pdf": "ページ", ".pptx": "スライド", ".xlsx": "シート"}.get(path.suffix.lower(), "部分")


# ------------------------------------------------------------------ 索引


def pages_of(path: Path, cached_only: bool = False) -> list[str] | None:
    """path のページごとの文字。cached_only なら、保存済みでないとき None。文字を取り出せないファイルは空のリスト。"""
    path = path.resolve()
    stat = path.stat()
    stamp = [INDEX_VERSION, stat.st_size, stat.st_mtime_ns]
    cache = INDEX_DIR / f"{hashlib.sha256(str(path).encode('utf-8')).hexdigest()[:32]}.json"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        if data["stamp"] == stamp:
            return data["pages"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if cached_only:
        return None
    try:
        pages = [] if stat.st_size > MAX_FILE_BYTES else extract(path)
    except OSError:
        raise  # 使用中・同期中などは一時的なことがあるので、結果を保存しない
    except Exception:
        pages = []  # 壊れている・暗号化されているなど
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    handbook._write_atomic(cache, json.dumps({"stamp": stamp, "pages": pages}, ensure_ascii=False).encode("utf-8"))
    return pages


def files_in(root: Path, course: str | None = None) -> list[Path]:
    """root の中の検索できるファイル(新しい順)。course は講義のフォルダ名の一部。"""
    if not root.exists():
        return []
    key = handbook._norm(course) if course else ""
    real_root = root.resolve()
    found = []
    for path in root.rglob("*"):
        # ~$ は Office が開いている間の一時ファイル
        if path.suffix.lower() not in SUFFIXES or path.name.startswith("~$"):
            continue
        try:  # 同期中のフォルダでは、一覧を作っている間にファイルが消えることがある
            if not path.is_file() or not path.resolve().is_relative_to(real_root):  # 保存先の外を指すリンクは読まない
                continue
            modified = path.stat().st_mtime
        except OSError:
            continue
        parts = path.relative_to(root).parts
        if key and (len(parts) < 2 or key not in handbook._norm(parts[0])):
            continue
        found.append((modified, path))
    return [path for _, path in sorted(found, key=lambda f: -f[0])]


def search(root: Path, query: str, course: str | None, limit: int, budget_s: float) -> dict:
    """query(空白区切りで AND)を含むページを、語が多く出てくる順に返す。budget_s 秒で読み切れなかったファイルは次の呼び出しに回す。"""
    if not handbook._norm(query):
        raise PortalError("query(探す言葉)を指定してください。")
    files = files_in(root, course)
    deadline = time.monotonic() + budget_s
    hits, named, unreadable, waiting, count = [], [], [], 0, 0
    for path in files:
        name = path.relative_to(root).as_posix()
        try:
            pages = pages_of(path, cached_only=time.monotonic() > deadline)
        except OSError:
            unreadable.append({"file": name, "reason": "開けない(使用中・同期中など)"})
            continue
        if pages is None:
            waiting += 1
            continue
        if reason := problem(pages):
            unreadable.append({"file": name, "reason": reason})
        found = handbook.search_pages(pages, query, limit=len(pages))
        count += len(found)
        hits += [{"file": name, "unit": unit(path), **hit} for hit in found[:3]]  # 1つの資料で埋まらないように
        if handbook.search_pages([name], query):
            named.append(name)
    hits.sort(key=lambda h: -h["matches"])
    result = {"root": str(root), "files": len(files), "count": count, "hits": hits[:limit]}
    if named:
        result["file_names"] = named[:limit]
    if unreadable:
        result["unreadable_count"] = len(unreadable)
        result["unreadable"] = unreadable[:20]
        result["unreadable_note"] = "本文をうまく検索できないファイル。見つからなくても、この中に書いてある可能性があることを利用者に伝えること。"
    if waiting:
        result["not_yet_indexed"] = waiting
        result["note"] = f"まだ読んでいないファイルが {waiting} 件ある。同じ引数でもう一度呼ぶと続きを読む。"
    return result


def read(root: Path, file: str, first: int, last: int) -> dict:
    path = (root / file).resolve()
    if not path.is_relative_to(root.resolve()) or path.suffix.lower() not in SUFFIXES or not path.is_file():
        raise PortalError("file は search_materials の file をそのまま指定してください。")
    pages = pages_of(path) or []
    if not any(p.strip() for p in pages):
        raise PortalError(f"{file} から文字を取り出せませんでした(画像だけの PDF など)。ファイル: {path}")
    if not 1 <= first <= len(pages) or last < first:
        raise PortalError(f"ページは 1〜{len(pages)} の範囲で指定してください。")
    last = min(last, len(pages))
    return {"file": file, "path": str(path), "unit": unit(path), "total": len(pages),
            "pages": [{"page": n, "text": pages[n - 1]} for n in range(first, last + 1)]}
