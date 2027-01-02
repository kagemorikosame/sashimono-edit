"""検証の道具（tools/verify.py）が CI の要約に書くもの

CI は以前、件数を取るためだけに pytest をもう 1 度回していた いまは verify.py が
1 回の実行から要約を作る ここが壊れると、CI で落ちたときにどのテストか分からない
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def verify() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify", ROOT / "tools" / "verify.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_counts_and_the_failed_names_are_kept(verify: ModuleType) -> None:
    """集計の行と落ちたテストの名前を要約に写す 取り損ねると CI のどれが落ちたか分からない"""
    output = "\n".join(
        [
            "....F.",
            "FAILED tests/test_x.py::test_y - AssertionError",
            "1 failed, 5 passed, 2 skipped in 3.10s",
        ]
    )
    assert verify.summarize(output, "3.12") == [
        "### Python 3.12: 1 failed, 5 passed, 2 skipped in 3.10s",
        "- FAILED tests/test_x.py::test_y - AssertionError",
    ]


#: -rs を付けた時の終わりの並び Windows の道の区切りと、行の番号の無い場所も入れる
SKIPPED_OUTPUT = """\
SKIPPED [9] tests/fake.py:1: 試験が印刷した字
=========================== short test summary info ===========================
SKIPPED [2] tests\\engine\\test_gl.py:30: GPU が無い: 理由の続き
SKIPPED [1] tests/test_media.py:12: ffmpeg が無い
SKIPPED [3] tests/engine/test_more.py: GPU が無い: 理由の続き
FAILED tests/test_x.py::test_y - AssertionError
1 failed, 5 passed, 6 skipped in 3.10s
"""


def test_the_reasons_for_skips_are_gathered(verify: ModuleType) -> None:
    """飛ばした理由が無いと、GPU の無い機械で描く試験が丸ごと飛んでも「通った」と読む（#587）

    理由ごとに足して多い順に並べ、落ちた試験の名前とは分ける
    """
    assert verify.skip_reasons(SKIPPED_OUTPUT) == [
        "飛ばした試験 6 件（確かめていない物）",
        "- 5 件 GPU が無い: 理由の続き",
        "- 1 件 ffmpeg が無い",
    ]
    assert verify.summarize(SKIPPED_OUTPUT, "3.12") == [
        "### Python 3.12: 1 failed, 5 passed, 6 skipped in 3.10s",
        "- FAILED tests/test_x.py::test_y - AssertionError",
        "",
        "飛ばした試験 6 件（確かめていない物）",
        "",
        "- 5 件 GPU が無い: 理由の続き",
        "- 1 件 ffmpeg が無い",
    ]


def test_the_same_reason_with_other_paths_is_one_line(verify: ModuleType) -> None:
    """一時フォルダの場所まで理由に数えると、同じ理由が試験の数だけ並び、ほかの理由が埋もれる"""
    refused = "リンクを作れない: [WinError 1314] 特権が無い"
    output = "\n".join(
        [
            "short test summary info",
            f"SKIPPED [1] tests/a.py:1: {refused}: 'C:\\\\1' -> 'D:\\\\2'",
            f"SKIPPED [1] tests/b.py:1: {refused}: 'C:\\\\3' -> 'D:\\\\4'",
            "SKIPPED [1] tests/c.py:1: 読めない: [Errno 2] 無い: '/tmp/5'",
            "2 passed, 3 skipped in 1.00s",
        ]
    )
    assert verify.skip_reasons(output)[1:] == [
        "- 2 件 リンクを作れない: [WinError 1314] 特権が無い",
        "- 1 件 読めない: [Errno 2] 無い",
    ]


def test_only_the_common_reasons_are_shown_next_to_the_result(verify: ModuleType) -> None:
    """残りの件数を書かないと、並んだ理由だけで全部と読み、飛んだ試験の数が合わない"""
    assert verify.skip_reasons(SKIPPED_OUTPUT, 1) == [
        "飛ばした試験 6 件（確かめていない物）",
        "- 5 件 GPU が無い: 理由の続き",
        "- 1 件 ほかの理由 1 種類",
    ]


def test_no_skips_add_nothing(verify: ModuleType) -> None:
    """飛ばしていない回に「飛ばした」の見出しを出すと、何か確かめ損ねたように読める"""
    assert verify.skip_reasons("== short test summary info ==\n5 passed in 1.00s\n") == []
    assert verify.skip_reasons("5 passed in 1.00s\n") == []


def test_the_real_pytest_lists_the_reasons(verify: ModuleType, tmp_path: Path) -> None:
    """渡す引数から s を落とすか、pytest が書き方を変えると、理由が黙って 1 つも出なくなる"""
    (tmp_path / "test_one.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='印の理由')\n"
        "def test_marked():\n    pass\n"
        "def test_called():\n    pytest.skip('呼んだ理由')\n",
        encoding="utf-8",
    )
    (pytest_step,) = [arguments for name, arguments in verify.STEPS if name == "pytest"]
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    completed = subprocess.run(
        [sys.executable, *pytest_step, "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True,
        encoding="utf-8",
        check=False,
        cwd=tmp_path,
        env={**environment, "PYTHONIOENCODING": "utf-8"},
    )
    assert sorted(verify.skip_reasons(completed.stdout)[1:]) == [
        "- 1 件 印の理由",
        "- 1 件 呼んだ理由",
    ]


def test_the_reasons_are_shown_next_to_the_result(
    verify: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """手元では pytest の出力が後の段に流れる 結果の隣に無いと「すべて通過」だけを見て、
    飛んだ試験まで確かめたと思う 飛ばしただけでは落とさない
    """

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        output = SKIPPED_OUTPUT.replace("1 failed, ", "")
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(verify.subprocess, "run", run)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert verify.main() == 0
    assert capsys.readouterr().out.splitlines()[-4:] == [
        "飛ばした試験 6 件（確かめていない物）",
        "- 5 件 GPU が無い: 理由の続き",
        "- 1 件 ffmpeg が無い",
        "すべて通過",
    ]


@pytest.mark.parametrize(
    "counts",
    [
        "3 skipped in 0.10s",
        "1 error in 0.50s",
        "no tests ran in 0.01s",
        "2 deselected in 0.02s",
        "1 xfailed, 1 xpassed in 0.30s",
    ],
)
def test_a_finished_run_without_passes_is_not_reported_as_stopped(
    verify: ModuleType, counts: str
) -> None:
    # 通ったものが無い回を「途中で止まった」と書くと、集め損ねた（1 error）のか
    # 本当に止まったのかを CI の要約から見分けられない
    (line,) = verify.summarize(f"=== {counts} ===", "3.12")
    assert line == f"### Python 3.12: {counts}"


def test_a_run_that_stopped_early_says_so(verify: ModuleType) -> None:
    # 集計の行が無いのに「通った」と読める要約を書くと、止まった CI を見落とす
    (line,) = verify.summarize("ImportError while loading conftest", "3.14")
    assert "見つからない" in line


#: pytest-xdist で並べて走らせたときの出力（-rfE --max-worker-restart=0 で、落ちる・
#: 準備で落ちる・プロセスごと落ちる試験を混ぜて手元で取った物を縮めた） 進み具合の
#: 前にワーカーを上げる行が、落ちた試験の前にはワーカーの名前の行が入る
XDIST_OUTPUT = """\
bringing up nodes...

.sFE[gw1] node down: Not properly terminated
F                                                                        [100%]
=================================== ERRORS ====================================
________________________ ERROR at setup of test_error _________________________
[gw0] win32 -- Python 3.14.6 J:\\venv\\Scripts\\python.exe
E       RuntimeError: boom
================================== FAILURES ===================================
__________________________________ test_fail __________________________________
[gw1] win32 -- Python 3.14.6 J:\\venv\\Scripts\\python.exe
E       assert 1 == 2
__________________________________ test_a.py __________________________________
[gw1] win32 -- Python 3.14.6 J:\\venv\\Scripts\\python.exe
worker 'gw1' crashed while running 'test_a.py::test_crash'
============================= slowest 30 durations =============================
3.54s call     tests/test_a.py::test_fail
0.61s setup    tests/test_a.py::test_error
=========================== short test summary info ===========================
FAILED test_a.py::test_fail - assert 1 == 2
FAILED test_a.py::test_crash - worker 'gw1' crashed while running 'test_a.py:...
ERROR test_a.py::test_error - RuntimeError: boom
2 failed, 1 passed, 1 skipped, 1 error in 0.99s
"""


class TestInParallel:
    """CI だけ pytest-xdist で並べて走らせる（#239）"""

    def test_the_counts_and_every_failed_name_are_read_from_xdist(self, verify: ModuleType) -> None:
        """並列の出力から集計の行と、落ちた・準備で落ちた・ワーカーごと落ちた名前を取る

        取り損ねると、CI の要約が「途中で止まった」や名前の無い失敗になり、どのテストが
        落ちたのかをログの中から探すことになる
        """
        assert verify.summarize(XDIST_OUTPUT, "3.14") == [
            "### Python 3.14: 2 failed, 1 passed, 1 skipped, 1 error in 0.99s",
            "- FAILED test_a.py::test_fail - assert 1 == 2",
            "- FAILED test_a.py::test_crash - worker 'gw1' crashed while running 'test_a.py:...",
            "- ERROR test_a.py::test_error - RuntimeError: boom",
        ]

    def test_the_slowest_list_is_not_taken_for_the_counts(self, verify: ModuleType) -> None:
        """--durations の行（秒と名前）を集計の行と取り違えない"""
        output = "\n".join(
            [
                "3 passed in 0.10s",
                "==== slowest 30 durations ====",
                "1.00s call     tests/test_x.py::test_passed_twice",
            ]
        )
        (line,) = verify.summarize(output, "3.12")
        assert line == "### Python 3.12: 3 passed in 0.10s"

    @pytest.mark.parametrize("workers", [None, "", "0", " 0 "])
    def test_without_the_variable_it_runs_in_one_process(
        self, verify: ModuleType, workers: str | None
    ) -> None:
        """手元の既定は直列 0 を入れれば CI でも直列へ戻せる（並列を疑うときの逃げ道）"""
        environment = {} if workers is None else {verify.WORKERS_VARIABLE: workers}
        assert verify.pytest_arguments(["-m", "pytest"], environment) == ["-m", "pytest"]

    def test_the_variable_spreads_the_tests_over_workers(self, verify: ModuleType) -> None:
        """xdist_group を効かせ、落ちたワーカーを立て直さない指定まで付ける

        ``loadgroup`` を付け忘れると同じワーカーにまとめたはずの試験がばらけ、
        立て直しを許すと Windows で落ちたあと pytest が戻らなかった
        """
        arguments = verify.pytest_arguments(["-m", "pytest"], {verify.WORKERS_VARIABLE: "4"})
        assert arguments == [
            "-m",
            "pytest",
            "-n",
            "4",
            "--dist",
            "loadgroup",
            "--max-worker-restart=0",
        ]

    def test_errors_are_listed_at_the_end(self, verify: ModuleType) -> None:
        """-rf だけでは ERROR の行が出ず、準備で落ちた試験の名前が要約に載らない"""
        (pytest_step,) = [arguments for name, arguments in verify.STEPS if name == "pytest"]
        report = next(argument for argument in pytest_step if argument.startswith("-r"))
        assert {"f", "E"} <= set(report[2:])

    @pytest.mark.parametrize("workers", ["-1", "abc", "4x", "1.5", "auto4"])
    def test_a_wrong_value_is_refused_with_its_name(self, verify: ModuleType, workers: str) -> None:
        """数か auto 以外は、環境変数の名前と値を出して止める

        そのまま ``-n`` へ渡すと pytest の引数の誤りとして止まり、どの設定が悪いのかが
        出力から読めない
        """
        with pytest.raises(ValueError, match=verify.WORKERS_VARIABLE) as raised:
            verify.pytest_arguments(["-m", "pytest"], {verify.WORKERS_VARIABLE: workers})
        assert repr(workers) in str(raised.value)

    @pytest.mark.parametrize("workers", ["auto", "1", "12"])
    def test_a_number_or_auto_is_accepted(self, verify: ModuleType, workers: str) -> None:
        """正しい値（数と auto）は拒まずに ``-n`` へ渡す

        拒む側の確かめを厳しくしすぎて正しい値まで拒むと、``_run_tests`` は pytest を
        起こさずに段を落とし、CI の検証が値を直すまで毎回失敗する
        """
        arguments = verify.pytest_arguments([], {verify.WORKERS_VARIABLE: workers})
        assert arguments[:2] == ["-n", workers]

    def test_a_wrong_value_stops_the_step_without_starting_pytest(
        self,
        verify: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """値の誤りは pytest を起こさず、原因の 1 行を出して段を落とす

        例外のまま抜けると、検証の残りの段も結果の一覧も出ずにトレースバックだけが残る
        """
        started: list[list[str]] = []
        monkeypatch.setattr(verify.subprocess, "run", lambda command, **_: started.append(command))
        returncode = verify._run_tests(ROOT, ["-m", "pytest"], {verify.WORKERS_VARIABLE: "-1"})
        assert returncode != 0
        assert started == []
        assert verify.WORKERS_VARIABLE in capsys.readouterr().err

    def test_the_tests_asked_for_are_handed_to_pytest(
        self, verify: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """環境変数を読む所から pytest を起こす所まで、並列の指定が届くこと

        引数を組み立てる所だけを試しても、``_run_tests`` が組み立てた物を使い忘れると
        CI は黙って直列のまま走り、速くならないのに検証は通る
        """
        seen: list[list[str]] = []

        def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen.append(command)
            return subprocess.CompletedProcess(command, 0, "1 passed in 0.01s\n", "")

        monkeypatch.setattr(verify.subprocess, "run", run)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        assert verify._run_tests(ROOT, ["-m", "pytest"], {verify.WORKERS_VARIABLE: "3"}) == 0
        assert seen[0][1:5] == ["-m", "pytest", "-n", "3"]


class TestReadingThisTree:
    """worktree で検証しても、その木のコードを試すこと（#102）"""

    def test_this_tree_comes_first(self, verify: ModuleType, tmp_path: Path) -> None:
        """立てないと .pth が指す本体の src が読まれ、worktree の変更を試さない"""
        environment = verify.own_environment(tmp_path, {"PATH": "x"})
        assert environment["PYTHONPATH"] == str(tmp_path / "src")

    def test_a_path_already_set_is_kept_behind(self, verify: ModuleType, tmp_path: Path) -> None:
        """手で立てた置き場を消すと、それを頼りにしていた試験が読めなくなる"""
        environment = verify.own_environment(tmp_path, {"PYTHONPATH": "手で足した"})
        assert environment["PYTHONPATH"].split(os.pathsep) == [str(tmp_path / "src"), "手で足した"]

    def test_a_child_python_imports_this_tree(self, verify: ModuleType, tmp_path: Path) -> None:
        """実際に子の Python を起こして、入っている本体ではなくこの木を読むこと

        環境変数を組み立てるだけの試験では、``.pth`` より先に並ぶかまでは分からない
        """
        package = tmp_path / "src" / "sashimono"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("WHERE = 'この木'\n", encoding="utf-8")
        found = subprocess.run(
            [sys.executable, "-c", "import sashimono; print(sashimono.WHERE)"],
            env={**verify.own_environment(tmp_path), "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        assert found.stdout.strip() == "この木"

    def test_every_step_is_run_with_this_tree_first(
        self, verify: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """組み立てた環境を段へ渡し忘れると、pytest が本体の src を読んだまま通る

        環境を作る所だけを見る試験では、``main`` から ``_run_tests`` を通って
        pytest を起こす道の渡し忘れを見つけられない 全部の段を差し替えて、
        受け取った環境を見る
        """
        seen: list[tuple[str, str]] = []

        def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            environment = kwargs.get("env") or {}
            seen.append((" ".join(command[1:3]), environment.get("PYTHONPATH", "")))
            return subprocess.CompletedProcess(command, 0, "1 passed in 0.01s\n", "")

        monkeypatch.setattr(verify.subprocess, "run", run)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        assert verify.main() == 0
        own = str(ROOT / "src")
        assert {step for step, _ in seen} >= {"-m pytest", "-m mypy"}
        for step, path in seen:
            assert path.split(os.pathsep)[0] == own, f"{step} に自分の木の src が渡っていない"


class TestAMissingSummary:
    """集計の行が無い回は通ったと言わない（PR #649 で 1 度 verify が集計を出さずに終わった）

    件数を読めない回を通ったと数えると、途中で止まった pytest や、``-q`` を重ねて集計を消した
    回（pyproject の addopts が ``-q`` なので -qq になる）を通ったと取り違える
    """

    @staticmethod
    def _run(
        verify: ModuleType, monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str
    ) -> int:
        def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, returncode, stdout, "")

        monkeypatch.setattr(verify.subprocess, "run", run)
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        monkeypatch.delenv(verify.WORKERS_VARIABLE, raising=False)
        result: int = verify._run_tests(ROOT, ["-m", "pytest"], dict(os.environ))
        return result

    def test_a_clean_exit_without_the_summary_fails(
        self,
        verify: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """集計の行が無い回は終了コード 0 でも落ちた扱い 通ったと数えると止まった回を見落とす"""
        assert self._run(verify, monkeypatch, 0, "....  [100%]\n") == 1
        assert "集計の行が無い（終了コード 0）" in capsys.readouterr().err

    def test_the_exit_code_of_a_stopped_run_is_kept_and_shown(
        self,
        verify: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # 落ち方（0xC0000005 のような Windows の例外の番号など）を後で見分けられるようにする
        assert self._run(verify, monkeypatch, 3221225477, "....") == 3221225477
        assert "終了コード 3221225477" in capsys.readouterr().err

    def test_a_run_with_the_summary_is_read_by_its_exit_code(
        self, verify: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """集計の行がある回は今までどおり終了コードで決める 変えると通った回まで落ちる"""
        assert self._run(verify, monkeypatch, 0, "..\n2 passed in 0.10s\n") == 0
        assert self._run(verify, monkeypatch, 1, "F.\n1 failed, 1 passed in 0.10s\n") == 1

    def test_a_colored_summary_is_read(
        self, verify: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """色の付いた集計の行（``PYTEST_ADDOPTS=--color=yes``）も集計として読む

        数の直前の色の印で語の境が無くなり、通った回を集計の無い回として落としていた
        """
        colored = "\x1b[32m\x1b[1m2 passed\x1b[0m\x1b[32m in 0.10s\x1b[0m\n"
        assert self._run(verify, monkeypatch, 0, colored) == 0
        assert verify.summarize(colored, "3.12")[0] == "### Python 3.12: 2 passed in 0.10s"

    def test_the_real_pytest_without_an_extra_quiet_prints_the_summary(
        self, tmp_path: Path
    ) -> None:
        """verify が渡す引数（-q を足さない）で、本物の pytest が集計の行を出す

        addopts の ``-q`` に verify が ``-q`` を足すと -qq になり、集計の行が消える
        """
        (tmp_path / "test_one.py").write_text("def test_one():\n    pass\n", encoding="utf-8")
        # 親の PYTEST_ADDOPTS（-v や -q）を子へ渡すと、集計の出る出ないが試験の外で決まる
        environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
            cwd=tmp_path,
            env=environment,
        )
        assert "1 passed" in completed.stdout
        doubled = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-q", "-p", "no:cacheprovider", str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
            cwd=tmp_path,
            env=environment,
        )
        # 子が正しく走り終えたうえで集計が無いことを見る 落ちて何も出さない回を数えない
        assert doubled.returncode == 0, doubled.stderr
        # -qq では集計の行が消える（verify が -q を足してはいけない理由）
        assert "1 passed" not in doubled.stdout
