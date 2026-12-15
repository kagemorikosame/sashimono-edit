r"""ファイルを確実に書き換える所（保存・錠・復旧の控え・フォルダの押さえ）の速さを測る（#610）

    .venv\Scripts\python.exe tools\bench_safe_io.py
    .venv\Scripts\python.exe tools\bench_safe_io.py --rounds 9 --json 後.json
    .venv\Scripts\python.exe tools\bench_safe_io.py --compare 前.json 後.json

守りを Rust（``native/src/safe_io.rs``）へ移す前と後で、同じ機械で同じ測りを回して比べる
項目ごとに ``--rounds`` 回測り、回ごとの 1 回あたりの時間（ミリ秒）の中央値と幅
（最大 − 最小）/ 中央値を出す 1 回が短い物は :data:`MIN_ROUND_SECONDS` に届くまで続けて呼び、
割って 1 回の時間にする（時計の刻みより短い物を 1 回ずつ測ると 0 か刻みの値しか出ない）
``--compare`` は 2 つの記録から前・後・比の Markdown の表を作る

測る物は Issue の「速さの比べ方」の 5 つ 作品の保存（小さい作品とクリップ 1000 個）・錠を取って
放す・復旧の控えを置く・AI の書き出しの前のフォルダの押さえ 作品の保存は画面の〔保存〕と同じく
``durable``（fsync）で書くので、ドライブの速さが大きく出る 比べるのは同じフォルダの上だけにする
"""

from __future__ import annotations

import argparse
import io
import json
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sashimono.core.io.folder_pin import pin_folder  # noqa: E402
from sashimono.core.io.locks import try_hold  # noqa: E402
from sashimono.core.io.recovery import backup_before_save  # noqa: E402
from sashimono.core.io.serialize import save_project  # noqa: E402
from sashimono.core.model import Clip, Project, Track, TrackKind  # noqa: E402
from sashimono.effects.sources import TEXT  # noqa: E402

#: 1 回の測りに使う最短の時間（秒）
MIN_ROUND_SECONDS = 0.3


def _project(clips: int) -> Project:
    """テキストのクリップを隙間なく並べた作品 素材を読まずに大きさだけを作る"""
    row = tuple(
        Clip(timeline_start=index * 30, duration=30, source=TEXT.create()) for index in range(clips)
    )
    base = Project.create()
    return base.with_timeline(replace(base.timeline, tracks=(Track(TrackKind.VIDEO, "V1", row),)))


def cases(folder: Path) -> dict[str, Callable[[], object]]:
    """測る項目 名前は表に出す 中身は 1 回分の呼び出し"""
    small, large = _project(10), _project(1000)
    small_path, large_path = folder / "小.sme", folder / "大.sme"
    lock = folder / "locks" / "a.lock"
    target = folder / "控えの元.sme"
    save_project(small, target)
    backups = folder / "state"
    pinned = folder / "書き出し先"
    pinned.mkdir()

    def hold_and_release() -> None:
        held = try_hold(lock)
        assert held is not None
        held.release()

    def pin() -> None:
        with pin_folder(pinned.resolve()) as folder_pin:
            folder_pin.verify()

    return {
        "作品の保存（クリップ 10 個）": lambda: save_project(small, small_path),
        "作品の保存（クリップ 1000 個）": lambda: save_project(large, large_path),
        "錠を取って放す": hold_and_release,
        "復旧の控えを置く": lambda: backup_before_save(target, backups, keep=20),
        "フォルダを押さえて放す": pin,
    }


def measure_once(call: Callable[[], object]) -> float:
    """1 回あたりのミリ秒 短い物は続けて呼んで割る"""
    count = 0
    started = time.perf_counter()
    while True:
        call()
        count += 1
        elapsed = time.perf_counter() - started
        if elapsed >= MIN_ROUND_SECONDS:
            return elapsed / count * 1000


def run(rounds: int) -> dict[str, list[float]]:
    """項目を順に巡らせて ``rounds`` 回測る 1 項目を続けて回すと、その間だけ重かったときに
    その項目の全部の回が引きずられる
    """
    with tempfile.TemporaryDirectory(prefix="bench-safe-io-") as raw:
        found = cases(Path(raw))
        for call in found.values():
            # 1 回目は読み込みや拡張の読み込みを含むので数えない
            call()
        values: dict[str, list[float]] = {name: [] for name in found}
        for _ in range(rounds):
            for name, call in found.items():
                values[name].append(measure_once(call))
        return values


def summary(values: list[float]) -> tuple[float, float]:
    """中央値と幅（最大 − 最小）/ 中央値"""
    center = statistics.median(values)
    return center, (max(values) - min(values)) / center if center else 0.0


def table(values: dict[str, list[float]]) -> str:
    lines = ["| 項目 | 中央値（ms） | 幅 | 回数 |", "|---|---:|---:|---:|"]
    for name, found in values.items():
        center, spread = summary(found)
        lines.append(f"| {name} | {center:.3f} | {spread:.0%} | {len(found)} |")
    return "\n".join(lines)


def compare(before: dict[str, list[float]], after: dict[str, list[float]]) -> str:
    lines = [
        "| 項目 | 前（ms） | 前の幅 | 後（ms） | 後の幅 | 比（後 / 前） |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, found in after.items():
        if name not in before:
            continue
        old, old_spread = summary(before[name])
        new, new_spread = summary(found)
        lines.append(
            f"| {name} | {old:.3f} | {old_spread:.0%} | {new:.3f} | {new_spread:.0%} "
            f"| {new / old:.2f} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--rounds", type=int, default=7, help="項目ごとに測る回数（5 以上）")
    parser.add_argument("--json", type=Path, help="回ごとの値をこの JSON へ書く")
    parser.add_argument(
        "--compare", nargs=2, type=Path, metavar=("前", "後"), help="2 つの記録を比べた表を出す"
    )
    arguments = parser.parse_args(argv)
    if arguments.compare:
        before, after = (json.loads(path.read_text("utf-8")) for path in arguments.compare)
        print(compare(before, after))
        return 0
    if arguments.rounds < 5:
        parser.error("中央値と幅を出すには 5 回以上回す")
    values = run(arguments.rounds)
    if arguments.json:
        arguments.json.write_text(json.dumps(values, ensure_ascii=False, indent=1), "utf-8")
    print(table(values))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
