r"""外の AI の通り道（#611）の速さを測る

    .venv\Scripts\python.exe tools\bench_ipc.py
    .venv\Scripts\python.exe tools\bench_ipc.py --rounds 9

本物の受け口を試しの名前で立て、次の 4 つを測る どれも回ごとの中央値を出し、回をまたいだ
中央値と幅（最小〜最大）を Markdown の表で出す

- つなぐ 受け口へ繋いで相手のユーザーを確かめ、閉じるまで（200 回の中央値）
- 小さい問い 1 往復（200 回の中央値） 外の AI の道具 1 回の通り道の分
- 上限に近い 1 通 :data:`~sashimono.external.limits.MAX_MESSAGE_BYTES` より 1 KiB 小さい問いを送り、
  小さい答えを受け取るまで（3 回の中央値）
- 続けて 1000 往復 小さい問いを 1000 回続けたときの 1 往復の中央値（溜めや受け口の席の詰まりを見る）

Windows は名前付きパイプ、Linux と macOS は Unix ドメインソケットを測る 同じ機械で前と後を
比べる（ほかの OS の値は CI の仮想機械での参考）
"""

from __future__ import annotations

import argparse
import io
import statistics
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sashimono.external import pipe  # noqa: E402
from sashimono.external.limits import MAX_MESSAGE_BYTES  # noqa: E402

#: 項目ごとの 1 回の測りで繰り返す数
REPEATS = {"つなぐ": 200, "小さい問い 1 往復": 200, "上限に近い 1 通": 3, "続けて 1000 往復": 1000}


def _answer(message: dict[str, Any]) -> dict[str, Any]:
    if message.get("method") == "big":
        # 大きい問いには小さい答えを返す 答えまで大きいと上限を越える
        return pipe.reply_ok({"size": len(message["params"]["x"])})
    return pipe.reply_ok({"echo": message})


def _median_seconds(call: Callable[[], object], count: int) -> float:
    times = []
    for _ in range(count):
        start = time.perf_counter()
        call()
        times.append(time.perf_counter() - start)
    return statistics.median(times)


def measure(rounds: int) -> dict[str, list[float]]:
    """項目ごとの、回ごとの中央値（秒）"""
    name = pipe.pipe_name(f"bench-{uuid.uuid4().hex[:12]}")
    server = pipe.PipeServer(_answer, name=name)
    server.start()
    small = {"method": "hello", "params": {"字": "あ"}}
    big = {"method": "big", "params": {"x": "a" * (MAX_MESSAGE_BYTES - 1024)}}

    def connect() -> None:
        connection = pipe._open(name, pipe.CONNECT_TIMEOUT)
        try:
            if not pipe.server_is_same_user(connection):
                raise SystemExit("受け口が今のユーザーの物ではない")
        finally:
            connection.close()

    calls: dict[str, Callable[[], object]] = {
        "つなぐ": connect,
        "小さい問い 1 往復": lambda: pipe.request(small, name=name),
        "上限に近い 1 通": lambda: pipe.request(big, name=name),
        "続けて 1000 往復": lambda: pipe.request(small, name=name),
    }
    results: dict[str, list[float]] = {key: [] for key in calls}
    try:
        # 初めの数回は拡張の読み込みと OS の用意が混ざるので数えない
        for _ in range(20):
            pipe.request(small, name=name)
        for _ in range(rounds):
            for key, call in calls.items():
                results[key].append(_median_seconds(call, REPEATS[key]))
    finally:
        server.stop()
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=5, help="回の数（5 以上）")
    options = parser.parse_args(argv)
    rounds = max(5, options.rounds)
    results = measure(rounds)
    print(f"{sys.platform} {rounds} 回")
    print("| 項目 | 中央値（ミリ秒） | 幅 |")
    print("|---|---:|---|")
    for key, values in results.items():
        middle = statistics.median(values) * 1000
        print(f"| {key} | {middle:.3f} | {min(values) * 1000:.3f}〜{max(values) * 1000:.3f} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
