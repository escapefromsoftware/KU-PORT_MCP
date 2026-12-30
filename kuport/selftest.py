"""動作テスト。MCP のツール run_tests と、コマンド(python -m kuport.selftest)の両方から使う。

- offline: 同梱のテスト(tests_public、偽の画面を使う)を別のプロセスで動かす。大学のサーバーには一切つながない
  (ログイン情報を渡さず、外部への通信も止める)。
- live: 実際の画面を、読み取りだけ・1画面ずつ順番に開いて、読み取れるかを確かめる。サーバーに負担をかけないよう、
  並行では動かさず、同じ範囲を続けて頼まれたら前の結果を返す。成績や予約の中身などは結果に入れない(件数だけ)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path

from .portal import ROOT, LoginRequired, PortalError

TESTS_DIR = ROOT / "tests_public"
RESULT_MARK = "KUPORT_SELFTEST_RESULT "  # 子プロセスの出力の中で、結果の JSON が入っている行の頭
RUNNING_ENV = "KUPORT_SELFTEST"  # テストの中からテストを呼んで、際限なく増えるのを防ぐ
OFFLINE_TIMEOUT_S = 300
FAILURES_MAX = 10
TRACE_CHARS = 1500
LIVE_INTERVAL_S = 300  # 同じ範囲の実機確認は、この秒数は繰り返さない
LIVE_TIMEOUT_S = 120
# 子プロセスに渡さない設定。空にしておくと .env からも読み込まれない(load_dotenv は、ある値を上書きしない)
SECRET_ENV = ("PORTAL_URL", "KUPORT_ID", "KUPORT_PASSWORD", "KUPORT_TOTP_SECRET", "KULMS_GOOGLE_ACCOUNT")

# ------------------------------------------------------------------ 動いているコードが古くないか


def _sources() -> dict[str, str]:
    """サーバーのソースファイル → 中身のハッシュ。"""
    found = {}
    for path in [ROOT / "server.py", *sorted((ROOT / "kuport").glob("*.py"))]:
        try:
            found[path.relative_to(ROOT).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return found


_LOADED = _sources()  # サーバーが起動したときのコード


def changed_sources() -> list[str]:
    """サーバーの起動後に変わったファイル。あれば、動いているサーバーは古いコードのまま。"""
    now = _sources()
    return sorted(name for name in _LOADED.keys() | now.keys() if _LOADED.get(name) != now.get(name))


# ------------------------------------------------------------------ offline(子プロセスの側)


def _refuse_network(event: str, args: tuple) -> None:
    """外部への通信を止める監査フック(この PC の中の通信だけ許す)。"""
    if event == "socket.getaddrinfo":
        host = args[0]
    elif event == "socket.connect":
        host = args[1][0] if isinstance(args[1], tuple) else None  # tuple でなければ、この PC の中のソケット
    else:
        return
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host not in (None, "", "localhost", "127.0.0.1", "::1"):
        raise OSError(f"テスト中は外部({host})に接続しません")


def _suite_result(tests_dir: Path, keyword: str | None) -> dict:
    loader = unittest.TestLoader()
    if keyword:
        loader.testNamePatterns = [f"*{keyword}*"]
    suite = loader.discover(str(tests_dir), top_level_dir=str(tests_dir))
    started = time.monotonic()
    # 進み具合の表示は標準エラーに出る。結果の JSON とは混ざらない
    result = unittest.TextTestRunner(verbosity=0, buffer=True).run(suite)
    failures = [{"test": test.id(), "kind": kind, "trace": trace[-TRACE_CHARS:]}
                for kind, items in (("失敗", result.failures), ("エラー", result.errors)) for test, trace in items]
    failures += [{"test": test.id(), "kind": "成功するはずのない成功", "trace": ""} for test in result.unexpectedSuccesses]
    return {"ok": result.wasSuccessful() and result.testsRun > 0, "ran": result.testsRun, "failed": len(failures),
            "skipped": len(result.skipped), "seconds": round(time.monotonic() - started, 1),
            "failures": failures[:FAILURES_MAX]}


def main(argv: list[str]) -> int:
    """python -m kuport.selftest [テスト名の一部]"""
    os.environ[RUNNING_ENV] = "1"
    for name in SECRET_ENV:
        os.environ[name] = ""
    sys.path.insert(0, str(ROOT))
    sys.addaudithook(_refuse_network)
    tests_dir = Path(os.environ.get("KUPORT_SELFTEST_DIR") or TESTS_DIR)
    result = _suite_result(tests_dir, argv[0] if argv else None)
    # 文字コードの設定に左右されないよう ASCII だけで書く
    print(RESULT_MARK + json.dumps(result), flush=True)
    return 0 if result["ok"] else 1


# ------------------------------------------------------------------ offline(サーバーの側)


async def run_offline(keyword: str | None = None, tests_dir: Path | None = None,
                      timeout_s: float = OFFLINE_TIMEOUT_S) -> dict:
    tests_dir = tests_dir or TESTS_DIR
    if os.environ.get(RUNNING_ENV):
        raise PortalError("テストの中からテストは実行できません。")
    if not tests_dir.is_dir():
        raise PortalError(f"テストのフォルダがありません: {tests_dir}")
    with tempfile.TemporaryDirectory(prefix="kuport-selftest-", ignore_cleanup_errors=True) as tmp:
        env = {**os.environ, **dict.fromkeys(SECRET_ENV, ""), "KUPORT_SELFTEST_DIR": str(tests_dir),
               "KUPORT_PROFILE_DIR": tmp,  # 万一ブラウザを開くテストがあっても、本物のプロファイルを使わせない
               "PYTHONIOENCODING": "utf-8"}
        # 標準入出力は MCP の通信に使っているので、子プロセスには引き継がない
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "kuport.selftest", *([keyword] if keyword else []), cwd=str(ROOT), env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
        except asyncio.TimeoutError:  # 3.10 では組み込みの TimeoutError と別のもの
            raise PortalError(f"テストが {timeout_s:.0f} 秒で終わらなかったため、止めました。") from None
        finally:
            if proc.returncode is None:  # 時間切れか、呼び出しの取り消し
                proc.kill()
                await proc.wait()
    line = next((ln for ln in reversed(out.decode("utf-8", "replace").splitlines()) if ln.startswith(RESULT_MARK)), None)
    if line is None:
        raise PortalError("テストを実行できませんでした。\n" + err.decode("utf-8", "replace")[-TRACE_CHARS:])
    result = json.loads(line[len(RESULT_MARK):])
    if not result["ran"] and not result["failed"]:
        result["message"] = f"名前に「{keyword}」を含むテストがありません。" if keyword else "テストが1つもありません。"
    return result


# ------------------------------------------------------------------ live

# 範囲の名前 → 確かめる関数。読めたら短い説明(件数だけ)を返し、読めなければ例外を出す
Check = Callable[[], Awaitable[str]]


class LiveTester:
    def __init__(self, checks: dict[str, Check], clock: Callable[[], float] = time.monotonic) -> None:
        self.checks = checks
        self.clock = clock
        self._done: dict[str, tuple[float, dict]] = {}

    async def run(self, areas: list[str]) -> dict:
        """areas を1つずつ順番に確かめる。ログインが要ると分かったら、残りはやめる(ログインを何度も試みないため)。"""
        results: dict[str, dict] = {}
        login: str | None = None
        for area in dict.fromkeys(areas):
            if login is not None:
                results[area] = {"status": "not_run", "detail": "ログインが必要なため、確かめていません。"}
                continue
            last = self._done.get(area)
            if last and self.clock() - last[0] < LIVE_INTERVAL_S:
                results[area] = {**last[1], "seconds_ago": round(self.clock() - last[0])}
                continue
            started = self.clock()
            try:
                result = {"status": "ok", "detail": await asyncio.wait_for(self.checks[area](), LIVE_TIMEOUT_S)}
            except LoginRequired as e:
                login = str(e)
                results[area] = {"status": "login_required"}
                continue  # ログインした後ですぐ確かめ直せるよう、覚えない
            except asyncio.TimeoutError:  # 3.10 では組み込みの TimeoutError と別のもの
                result = {"status": "failed", "detail": f"{LIVE_TIMEOUT_S} 秒で終わりませんでした。"}
            except Exception as e:
                result = {"status": "failed", "detail": f"{type(e).__name__}: {str(e)[:300]}"}
            result["seconds"] = round(self.clock() - started, 1)
            self._done[area] = (self.clock(), result)
            results[area] = result
        out: dict = {"ok": all(r["status"] == "ok" for r in results.values()), "areas": results}
        if login is not None:
            out["login_required"] = login
        if any("seconds_ago" in r for r in results.values()):
            out["note"] = (f"seconds_ago のある範囲は、大学のサーバーに負担をかけないよう、{LIVE_INTERVAL_S // 60} 分以内に"
                           "確かめた結果をそのまま返しています。")
        return out


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
