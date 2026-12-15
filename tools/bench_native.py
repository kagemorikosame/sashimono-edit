r"""Rust へ移した処理を、残してある Python（numpy）の版と同じ入力で比べる（#607）

    .venv\Scripts\python.exe tools\bench_native.py
    .venv\Scripts\python.exe tools\bench_native.py --rounds 15

項目ごとに Python の版と Rust の版を交互に回し、1 回あたりの時間（ミリ秒）の中央値・比・揺れ
（回ごとの値の幅 / 中央値）と、1 回の呼び出しで Python のメモリの山がどれだけ上がるか
（tracemalloc numpy の配列も数える）を Markdown の表で出す 拡張を初めて読む時間も子の
Python で測る（起動や最初の 1 コマが重くならないかを見る）

音の処理は 1 秒（48 kHz の 2 チャンネル）を単位にする 映像（1080p の 1 コマ）の処理を移したら、
ここに項目を足す 比べる間は Python の版を消さない（:data:`CASES` が両方を呼ぶ）
"""

from __future__ import annotations

import argparse
import gc
import io
import statistics
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import numpy as np  # noqa: E402

from sashimono.effects.audio import AudioContext  # noqa: E402
from sashimono.effects.limiter import (  # noqa: E402
    limit,
    limit_numpy,
    limiter_history,
    reduction,
    reduction_numpy,
)

RATE = 48_000
#: 1 回の測りに使う最短の時間（秒） 短い処理はこの時間に届くまで続けて呼び、1 回の時間を割って出す
MIN_ROUND_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class Case:
    """比べる 1 項目 ``python`` と ``rust`` は同じ入力を閉じ込めた呼び出し"""

    name: str
    python: Callable[[], object]
    rust: Callable[[], object]


def _sound(seconds: float, scale: float, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (rng.standard_normal((round(seconds * RATE), 2)) * scale).astype(np.float32)


def cases() -> list[Case]:
    """比べる項目 どれも本番で呼ばれる形の入力にする"""
    values = {"ceiling": -1.0, "release": 150.0}
    loud = _sound(1.0, 0.8)
    quiet = _sound(1.0, 0.05)
    whole = AudioContext(0, RATE, RATE)
    # ミキサは 0.34 秒の区切りに、戻る速さの 10 倍（既定 1.5 秒）の前の音を足して頼む
    history = round(limiter_history(values) * RATE)
    chunk = _sound(history / RATE + 0.34, 0.8, seed=2)
    part = AudioContext(0, RATE, len(chunk), keep_from=history)
    # 音量の見積もり（#494）は 5 ms を 20 に割った刻みで、10 分の作品なら 12 万個
    rng = np.random.default_rng(3)
    wanted = np.where(rng.random(120_000) < 0.05, rng.random(120_000), 0.0)
    interval = 0.1 / 20
    return [
        Case(
            "リミッター 1 秒（山あり）",
            lambda: limit_numpy(loud, values, whole),
            lambda: limit(loud, values, whole),
        ),
        Case(
            "リミッター 1 秒（山なし）",
            lambda: limit_numpy(quiet, values, whole),
            lambda: limit(quiet, values, whole),
        ),
        Case(
            "リミッター 再生の 1 区切り（0.34 秒 + 前の音 1.5 秒）",
            lambda: limit_numpy(chunk, values, part),
            lambda: limit(chunk, values, part),
        ),
        Case(
            "音量の見積もりの均し（10 分ぶん 12 万個）",
            lambda: reduction_numpy(wanted, interval, 0.15),
            lambda: reduction(wanted, interval, 0.15),
        ),
    ]


def per_call_ms(call: Callable[[], object]) -> float:
    """``call`` 1 回の時間（ミリ秒） 短い物は :data:`MIN_ROUND_SECONDS` に届くまで続けて呼ぶ"""
    count = 1
    while True:
        started = time.perf_counter()
        for _ in range(count):
            call()
        spent = time.perf_counter() - started
        if spent >= MIN_ROUND_SECONDS:
            return spent / count * 1000.0
        count *= 2 if spent <= 0 else max(2, int(MIN_ROUND_SECONDS / spent * 1.2))


def peak_kib(call: Callable[[], object]) -> float:
    """``call`` 1 回で Python のメモリの山がどれだけ上がるか（KiB）

    tracemalloc は numpy の配列も数える Rust の側は配列を numpy に作らせて書くだけで、
    自分では大きな物を作らない（作れば数えられないので、ここで少なく見える）
    """
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        call()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return max(peak - before, 0) / 1024.0


@dataclass(frozen=True, slots=True)
class Measured:
    """1 項目の結果 時間はミリ秒"""

    name: str
    python: list[float]
    rust: list[float]
    python_kib: float
    rust_kib: float

    @staticmethod
    def spread(samples: list[float]) -> float:
        """揺れ（幅 / 中央値） 大きい項目の比は当てにしない"""
        middle = statistics.median(samples)
        return (max(samples) - min(samples)) / middle if middle > 0 else 0.0

    @property
    def ratio(self) -> float:
        """Rust / Python 1 より小さければ Rust が速い"""
        return statistics.median(self.rust) / statistics.median(self.python)


def measure(case: Case, rounds: int) -> Measured:
    """Python の版と Rust の版を交互に ``rounds`` 回ずつ測る

    片方を続けて回すと、その間だけ重かった（裏で別の仕事が走った）分が片方にだけ載る
    """
    case.python()
    case.rust()
    python: list[float] = []
    rust: list[float] = []
    for _ in range(rounds):
        python.append(per_call_ms(case.python))
        rust.append(per_call_ms(case.rust))
    return Measured(case.name, python, rust, peak_kib(case.python), peak_kib(case.rust))


def load_ms(root: Path = ROOT, repeat: int = 5) -> list[float]:
    """拡張を初めて読む時間（ミリ秒） 子の Python で読み込みだけを測る

    同じプロセスでは 2 回目から読み込みが済んでいて測れない
    """
    script = (
        "import sys, time; sys.path.insert(0, sys.argv[1]); import numpy; "
        "t = time.perf_counter(); import sashimono.native._ext; "
        "print((time.perf_counter() - t) * 1000)"
    )
    found: list[float] = []
    for _ in range(repeat):
        completed = subprocess.run(
            [sys.executable, "-c", script, str(root / "src")],
            check=True,
            capture_output=True,
            text=True,
        )
        found.append(float(completed.stdout.strip()))
    return found


def table(results: list[Measured], load: list[float]) -> list[str]:
    """Markdown の表 PR と Issue にそのまま貼る"""
    lines = [
        "| 項目 | Python の版（ms） | Rust の版（ms） | 比（Rust / Python） | 揺れ Python / Rust"
        " | メモリの山 Python / Rust（KiB） |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for item in results:
        lines.append(
            f"| {item.name} | {statistics.median(item.python):.3f} | "
            f"{statistics.median(item.rust):.3f} | {item.ratio:.2f} | "
            f"{Measured.spread(item.python):.0%} / {Measured.spread(item.rust):.0%} | "
            f"{item.python_kib:.0f} / {item.rust_kib:.0f} |"
        )
    lines.append(
        f"| 拡張を初めて読む（子の Python {len(load)} 回） | ─ | "
        f"{statistics.median(load):.2f} | ─ | ─ / {Measured.spread(load):.0%} | ─ |"
    )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=9, help="1 項目を何回ずつ測るか")
    args = parser.parse_args(argv)
    results = [measure(case, args.rounds) for case in cases()]
    print("\n".join(table(results, load_ms())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
