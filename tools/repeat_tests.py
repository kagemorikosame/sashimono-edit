"""選んだ試験を何十回も走らせて、たまにだけ落ちる試験を捕まえる（#656）

    .venv\\Scripts\\python.exe tools\\repeat_tests.py --times 50 tests/external/test_pipe.py

CI でたまに落ちる試験は、走らせ直すと通るので、落ちた形も直ったかも 1 回の検証では分からない
手元に無い OS（macOS と Linux）では、ci.yml の手動の実行から同じ道具を走らせる

1 回ごとに別の pytest を起こす 同じプロセスの中で繰り返すと、前の回が残した物の上で走り、
CI で初めて走る時と違う形になる 並べて走らせるのは、待ち方の誤りが CPU の混んだ時に出るため
"""

from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from verify import own_environment  # noqa: E402

#: 1 本でも通った回の集計の行 全部を飛ばした回も pytest は 0 で終わるので、これが無い回を
#: 通ったと数えると、1 度も走っていない試験を「50 回落ちなかった」と言ってしまう
_PASSED = re.compile(r"\b[1-9]\d* passed\b")

#: 1 回の結果 終了コードと出力
Result = tuple[int, str]

#: 1 回を待つ秒数 たまに固まる試験も捕まえたい 待ち続けると、残りの回も結果も出ない
LIMIT = 900
#: 待ちきれずに止めた回の終了コード（GNU の timeout と同じ） pytest は 0〜5 しか使わない
TIMED_OUT = 124


def run_once(tests: Sequence[str], limit: float = LIMIT) -> Result:
    # 控え（.pytest_cache）は並んだ回が書き合うので使わない 遅い順も出すのは、手元に無い
    # OS で遅い試験を軽くした時に、検証の全部を回さずに前と後を測れるようにするため
    command = [
        *(sys.executable, "-m", "pytest", "-rfEs", "--durations=30"),
        *("-p", "no:cacheprovider", *tests),
    ]
    # パイプで受けると、試験が起こしたプロセスが残った時に、pytest を止めても読み終わらない
    with tempfile.TemporaryFile() as written:
        try:
            code = subprocess.run(
                command,
                cwd=ROOT,
                check=False,
                stdout=written,
                stderr=subprocess.STDOUT,
                env={**own_environment(ROOT), "PYTHONIOENCODING": "utf-8"},
                timeout=limit,
            ).returncode
        except subprocess.TimeoutExpired:
            code = TIMED_OUT
        written.seek(0)
        return code, written.read().decode("utf-8", "replace").replace("\r\n", "\n")


def repeat(
    tests: Sequence[str],
    times: int,
    jobs: int,
    run: Callable[[Sequence[str]], Result] = run_once,
) -> int:
    """``times`` 回走らせ、落ちた回の出力を全部出す 落ちた回の数を返す

    落ちても残りを続ける 何回に 1 回落ちるかが、直った後に何回回せば足りるかの目安になる
    """
    broken = 0
    last = ""
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        waiting = [pool.submit(run, tests) for _ in range(times)]
        for number, future in enumerate(as_completed(waiting), 1):
            code, last = future.result()
            if code == 0 and _PASSED.search(last):
                continue
            broken += 1
            why = f"終了コード {code}" if code else "1 本も走っていない"
            if code == TIMED_OUT:
                why = "終わらないので止めた"
            print(f"\n=== {number} 回目に終わった回が落ちた（{why}） ===\n{last}", flush=True)
    if not broken:
        # 何本を走らせ、何を飛ばしたかを 1 回分だけ見せる
        print(last)
    print(f"{times} 回のうち {broken} 回落ちた")
    return broken


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("1 以上の数にする")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--times", type=_positive, default=50, help="回す回数")
    parser.add_argument("--jobs", type=_positive, default=4, help="同時に走らせる数")
    parser.add_argument("--limit", type=_positive, default=LIMIT, help="1 回を待つ秒数")
    parser.add_argument("tests", nargs="+", help="試験のファイルか名前")
    given = parser.parse_args(argv)
    run = partial(run_once, limit=given.limit)
    return 1 if repeat(given.tests, given.times, given.jobs, run) else 0


if __name__ == "__main__":
    raise SystemExit(main())
