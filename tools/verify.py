"""Rust の部品の組み立て・ruff・mypy・pytest をまとめて走らせる

    .venv\\Scripts\\python.exe tools\\verify.py

1 つでも落ちたら終了コードが非 0 になる シェルでパイプに繋ぐと終了コードが
最後のコマンドのものに化けるので、判定はここで行う
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TARGETS = ["src", "tests", "tools"]

STEPS: list[tuple[str, list[str]]] = [
    # Rust で書いた部品（tools/build_native.py #607）を pytest より先に組む 古い拡張のまま
    # 試験すると、直した Rust が 1 行も通らないのに通ったと出る 変わっていなければ組まない
    # Rust の道具（rustup と cargo）と maturin が無ければ、入れ方を言ってここで落ちる
    ("Rust の部品", ["tools/build_native.py"]),
    # 書式（rustfmt）・規約（clippy の警告も止める）・使用許諾の一覧（Cargo.lock と照らす）
    ("Rust の書式と規約", ["tools/build_native.py", "lint"]),
    ("ruff (書式)", ["-m", "ruff", "format", "--check", *TARGETS]),
    ("ruff (規約)", ["-m", "ruff", "check", *TARGETS]),
    # 型も ruff と同じ 3 か所を見る tools/ を外すと、本体の形が変わって古くなった道具の
    # 呼び方が、道具を走らせるまで見つからない
    ("mypy", ["-m", "mypy", *TARGETS]),
    # -q は pyproject の addopts にもある 2 つ重ねると集計の行まで消えるので、ここでは
    # 足さない -rfE は落ちたテストと、準備で落ちたテスト（ERROR）の名前を最後に並べる
    # （CI の要約に写す） -rf だけでは ERROR の行が出ず、要約に名前が載らなかった
    # s は飛ばした試験の理由を並べる（#587） 無いと、飛んだだけの試験を通ったと取り違える
    # --durations は遅いテストの上位を出す 手元と CI で飛ぶテストが違い、手元の内訳では
    # CI の時間を説明できなかった（#239） CI のログに残せば、遅くなったときに原因を追える
    ("pytest", ["-m", "pytest", "-rfEs", "--durations=30"]),
    # 文章に句点を使わない約束 データとしての句点は見ない（tools/punctuation.py）
    ("句点", ["tools/punctuation.py"]),
    # 試験に壊れたときに何が起きるかを書き添える約束（tools/test_notes.py #363）
    # 書き添えの無い試験は、落ちたときに直すのか消すのかを次の人が決められない
    ("試験の書き添え", ["tools/test_notes.py"]),
    # tr に通した文言に本体のどの言語も訳を持つ・古い訳が残っていない（tools/i18n.py #578）
    # 見るのは tr に通した文言だけなので、まだ移していない画面では落ちない
    ("言語の表", ["tools/i18n.py", "check"]),
    # SDK の部品を入れた木で、Node.js が engines の下限（脆弱性の修正版）に届いているか
    # CI の npm ci --engine-strict と同じ検査を手元でもする（tools/node_floor.py #586）
    ("Node.js の下限", ["tools/node_floor.py", "local"]),
]


def own_environment(root: Path, base: dict[str, str] | None = None) -> dict[str, str]:
    """この木の ``src`` を先に読ませる環境変数

    ``.venv`` には本体の木が editable install で入っていて、``.pth`` が本体の
    ``src`` を指している worktree で検証しても、立てなければ pytest が読むのは
    本体の ``src`` で、worktree で書いたコードは 1 行も通らないのに「すべて通過」と
    出る（#102） ``PYTHONPATH`` は ``.pth`` より先に並ぶので、ここに立てれば勝つ
    すでに立っている値は後ろに残す（手で足した置き場を消さない）
    """
    environment = dict(os.environ if base is None else base)
    own = str(root / "src")
    rest = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = own + (os.pathsep + rest if rest else "")
    return environment


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    failures: list[str] = []
    skipped: list[str] = []
    environment = own_environment(root)

    for name, arguments in STEPS:
        print(f"\n=== {name} ===", flush=True)
        if name == "pytest":
            returncode = _run_tests(root, arguments, environment, skipped)
        else:
            returncode = subprocess.run(
                [sys.executable, *arguments], cwd=root, check=False, env=environment
            ).returncode
        if returncode != 0:
            failures.append(name)

    print()
    # 結果の行のすぐ上に出す pytest の出力の中だけだと、後の段に流されて「すべて通過」しか
    # 目に入らず、GPU や ffmpeg の無い機械で飛んだ試験まで確かめたと思わせる（#587）
    for line in skipped:
        print(line)
    if failures:
        print("失敗: " + "、".join(failures))
        return 1
    print("すべて通過")
    return 0


#: テストを並べて走らせる数（pytest-xdist の ``-n``） 数か ``auto`` を入れる
#: 立てなければ（または 0 なら）直列 CI だけが立てる 手元で既定を直列にしておくのは、
#: 落ちたときの出力が 1 本の流れで読め、ほかの作業と CPU を取り合わないため
#: CI で並列を疑うときは、ci.yml のこの値を 0 にすれば元の直列へ戻せる
WORKERS_VARIABLE = "SASHIMONO_TEST_WORKERS"


def pytest_arguments(arguments: list[str], environment: dict[str, str]) -> list[str]:
    """pytest の引数に、環境変数で頼まれた並列の指定を足す

    ``--dist loadgroup`` にするのは ``xdist_group`` を効かせるため 既定の ``load`` は
    印を見ずに 1 本ずつ配るので、同じワーカーにまとめたつもりの試験がばらける

    ``--max-worker-restart=0`` は、試験がプロセスごと落ちた（access violation など）ときに
    ワーカーを立て直さず、落ちた試験の名前を出して終えるため Windows で立て直させると、
    落ちたあと次のワーカーが上がらず pytest が戻らなかった（手元で確かめた） 直列でも
    プロセスが落ちればそこで止まるので、立て直さなくても失うものは無い

    値は数か ``auto`` だけを受ける ほかの値（``-1`` や ``abc``）をそのまま ``-n`` へ渡すと、
    pytest が引数の誤りとして止まり、どの環境変数が悪いのかが出力から読めない
    """
    workers = environment.get(WORKERS_VARIABLE, "").strip()
    if workers in ("", "0"):
        return arguments
    if workers != "auto" and re.fullmatch(r"[0-9]+", workers) is None:
        raise ValueError(f"{WORKERS_VARIABLE} は 0 以上の数か auto にする（0 で直列）: {workers!r}")
    return [*arguments, "-n", workers, "--dist", "loadgroup", "--max-worker-restart=0"]


def _run_tests(
    root: Path, arguments: list[str], base: dict[str, str], skipped: list[str] | None = None
) -> int:
    """pytest を回し、件数と落ちたテストの名前を CI の要約にも残す

    ``skipped`` を渡すと、飛ばした試験の理由の行（:func:`skip_reasons`）を足す

    CI はこれとは別に件数を取るためだけにもう 1 度 pytest を回していた 時間が倍に
    なるうえ、たまにだけ落ちるテストを踏む回数も倍になる（PR #12） 1 回で済ませる
    """
    environment = {**base, "PYTHONIOENCODING": "utf-8"}
    # 値の誤りは pytest を起こす前に、何が悪いかを 1 行で出して止める 例外のまま
    # 抜けると、ほかの段の結果より先にトレースバックが並び、原因の行が埋もれる
    try:
        command = pytest_arguments(arguments, environment)
    except ValueError as exc:
        print(f"pytest を起こせない: {exc}", file=sys.stderr)
        return 2
    completed = subprocess.run(
        [sys.executable, *command],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
    )
    print(completed.stdout, end="")
    print(completed.stderr, end="", file=sys.stderr)
    if skipped is not None:
        skipped.extend(skip_reasons(completed.stdout, SHOWN_REASONS))
    returncode = completed.returncode
    if not any(_COUNTS.search(line) for line in _plain(completed.stdout).splitlines()):
        # 集計の行が無い回は、通ったのか落ちたのかを件数で読めない pytest が途中で止まった
        # （プロセスごと落ちた・止められた）か、``-q`` を重ねて集計を消した（pyproject の
        # addopts が ``-q`` なので、もう 1 つ足すと -qq になり集計の行が出ない） 終了コードが 0 でも
        # 通ったとは言わない 終了コードは落ち方を見分けるのに要るので出しておく
        print(
            f"pytest の集計の行が無い（終了コード {returncode}）"
            " 途中で止まったか、-q を重ねて集計を消した",
            file=sys.stderr,
        )
        returncode = returncode or 1
    elif returncode != 0:
        print(f"pytest の終了コード {returncode}", file=sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        # 要約は見やすくするためのおまけ 書けなくても検証の結果（終了コード）は
        # 変えない ここで例外になると、pytest の結果そのものが見えなくなる
        try:
            with Path(summary).open("a", encoding="utf-8") as handle:
                for line in summarize(completed.stdout, version):
                    handle.write(line + "\n")
        except OSError as exc:
            print(f"CI の要約に書けなかった: {exc}", file=sys.stderr)
    return returncode


#: pytest の集計の行 通ったものが無くても（飛ばしただけ、集め損ねただけ、1 本も
#: 無い）集計の行は出る passed と failed だけを探すと、それを「途中で止まった」と
#: 取り違える
_COUNTS = re.compile(
    r"\b\d+ (passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b"
    r"|no tests ran"
)

#: 端末の色の印（ESC [ ... m など） ``PYTEST_ADDOPTS=--color=yes`` のときは集計の行の数の直前に
#: 付き、``_COUNTS`` の語の境（``\b``）が「m」と数字の間に無いので、通った回を見落とす
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _plain(output: str) -> str:
    """色の印を除いた pytest の出力 集計の行を色に関わらず読むため"""
    return _ANSI.sub("", output)


#: pytest の ``-rs`` の行 ``SKIPPED [件数] 場所: 理由`` 場所は行の番号が付かないこともある
_SKIPPED = re.compile(r"^SKIPPED \[(\d+)\] .+?\.py(?::\d+)?: (.+)$")

#: OS の誤りの文の終わりに付く場所（``: '元' -> '先'``） 一時フォルダの名前は試験ごとに違う
_WHERE = re.compile(r":? '[^']*'(?: -> '[^']*')?$")


#: 結果のすぐ上に並べる理由の数 手元では理由が 90 種類ほどあり、全部を並べると結果の行が流れる
#: 全部は pytest の出力と CI の要約に出る
SHOWN_REASONS = 10


def skip_reasons(output: str, most: int | None = None) -> list[str]:
    """飛ばした試験を理由ごとにまとめた行 多い順 1 本も飛ばしていなければ空（#587）

    理由は pytest が出す字のまま分ける 言い換えの表を持つと、理由が増えるたびに直す所が増える
    終わりの場所だけは落とす 残すと、リンクを作れない機械で同じ理由が試験の数だけ並ぶ
    ``most`` を渡すと多い方からその数だけを並べ、残りは件数だけを書く
    """
    # 落ちた試験が印刷した字を拾わないよう、pytest が名前を並べる所より後だけを読む
    _, found, listed = _plain(output).rpartition("short test summary info")
    counts: Counter[str] = Counter()
    for line in listed.splitlines() if found else []:
        if match := _SKIPPED.match(line):
            reason = _WHERE.sub("", match[2].removeprefix("Skipped: ").strip())
            counts[reason] += int(match[1])
    if not counts:
        return []
    shown = counts.most_common(most)
    left = counts.total() - sum(count for _, count in shown)
    rest = [f"- {left} 件 ほかの理由 {len(counts) - len(shown)} 種類"] if left else []
    return [
        f"飛ばした試験 {counts.total()} 件（確かめていない物）",
        *(f"- {count} 件 {reason}" for reason, count in shown),
        *rest,
    ]


def summarize(output: str, version: str) -> list[str]:
    """pytest の出力から、要約に書く行を作る 集計の行・落ちたテストの名前・飛ばした理由"""
    lines = [line for line in _plain(output).splitlines() if line.strip()]
    counts = next(
        (line for line in reversed(lines) if _COUNTS.search(line)),
        "集計の行が見つからない（pytest が途中で止まった）",
    )
    failed = [f"- {line}" for line in lines if line.startswith(("FAILED", "ERROR"))]
    skipped = skip_reasons(output)
    if skipped:
        # 空の行で分ける 続けて書くと、Markdown では落ちた試験と同じ並びの続きに見える
        skipped = ["", skipped[0], "", *skipped[1:]]
    return [f"### Python {version}: {counts.strip('= ')}", *failed, *skipped]


if __name__ == "__main__":
    raise SystemExit(main())
