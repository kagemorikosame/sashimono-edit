"""配る zip（パッケージ版）でだけ通る道

開発環境では ``sys.frozen`` が無いので、ここにある道は普段まったく通らない
壊れても誰も気づかないまま配ることになるので、固めた状態を真似て確かめる
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import os
import re
import subprocess
import sys
import threading
import time
import types
import zipfile
from collections.abc import Collection, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from sashimono import runtime as runtime_module
from sashimono.app import SELF_CHECK_FLAG, main
from sashimono.compat.aviutl.catalog import PORTABLE_SCRIPTS_DIR, default_script_roots
from sashimono.core.model import Project
from sashimono.runtime import (
    _HERE_OPTIONS,
    FeaturePack,
    app_dir,
    install_command,
    install_runtime,
    pip_arguments,
    run_pip,
    run_pip_here,
)
from sashimono.selfcheck import CheckResult, format_results, run_self_check
from sashimono.update.package import extract_package
from tests.fake_python_dll import just_below, minimum_python, python_dll_bytes

ROOT = Path(__file__).resolve().parent.parent
#: 試験が子として起こす本物の Python frozen の試験は sys.executable を exe へ差し替える
REAL_PYTHON = sys.executable


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """固めた exe として動いているふりをする 返すのは exe の場所"""
    executable = tmp_path / "Sashimono" / "Sashimono.exe"
    executable.parent.mkdir()
    executable.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))
    return executable


def _refuse_children(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """子のプロセスを起こしたら落とす 配布版の導入と確かめは、もう子を起こさない

    起こそうとした物を返す pip は起こした子の失敗を黙って捨てる所がある（名乗りの rustc）ので、
    落ちたことだけでなく、起こそうとしたことも見られるようにする
    """
    tried: list[object] = []

    def refuse(*arguments: object, **_: object) -> None:
        tried.append(arguments)
        raise AssertionError(f"子のプロセスを起こした: {arguments}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    return tried


@dataclasses.dataclass
class StuckPip:
    """戻らない pip ``entered`` は pip に入った知らせ ``release`` を立てると戻る"""

    entered: threading.Event
    release: threading.Event


#: 試験の後で、残った pip が戻るのを待つ秒数 試験の中身の待ちではなく後始末の待ちなので
#: 長めに取る 待ちきれずに次の試験へ進むと、残った pip が次の試験の差し替えの上で走る
_CLEANUP_SECONDS = 120.0


#: 後始末で、待つだけで終わらないスレッドへ中断を投げ込むまでの秒数
_CLEANUP_PATIENCE_SECONDS = 2.0


def _running_pip(thread_id: int) -> bool:
    """そのスレッドが今 ``run_pip_here`` の中にいるか（錠を待っている所も含む）

    中断を投げるのは pip を走らせている作業スレッドだけにする 中断の見張り
    （``sashimono-pip-cancel`` の ``_CancelGuard.watch``）はこの例外を受けないので、投げると
    未処理のスレッド例外の警告が出る（PR #267 のレビュー） 名前ではなく、いま積まれている
    呼び出しで見分ける 試験が起こした名前の無いスレッドも、pip に入っていれば拾える
    """
    frame = sys._current_frames().get(thread_id)
    target = runtime_module.run_pip_here.__code__
    while frame is not None:
        if frame.f_code is target:
            return True
        frame = frame.f_back
    return False


def _wait_until_the_pip_is_back(
    started: Collection[threading.Thread] = (), seconds: float = _CLEANUP_SECONDS
) -> None:
    """残った pip が錠と標準出力を返し、作業スレッドが終わるまで待つ

    ``started`` は試験の中で起こしたスレッド 名前で選ばずに全部待つ 試験が自分で起こした
    名前の無いスレッドが ``run_pip_here`` を呼び、錠を取る前に試験が落ちると、名前でも錠でも
    見えないまま後始末を抜け、偽の pip と ``PIP_NO_INDEX`` が戻った後で本物の pip を
    走らせうる（PR #267 のレビュー） 少し待っても終わらなければ、pip を走らせている
    スレッドだけに中断を投げ込んでから待つ（:func:`_running_pip`） 中断の見張りなど
    ほかのスレッドは、投げずに終わるのを待つ
    """
    deadline = time.monotonic() + seconds
    patience = time.monotonic() + _CLEANUP_PATIENCE_SECONDS
    asked = False
    while True:
        workers = [
            thread
            for thread in (*started, *threading.enumerate())
            if thread.is_alive() and (thread in started or thread.name == "sashimono-pip")
        ]
        if not workers and not runtime_module.pip_left_running():
            break
        if not asked and time.monotonic() > patience:
            # 中断の要求を出してから待つ 導入ボタンの中断と同じ例外なので、pip の中なら
            # 片付けて返り、錠を待っている所なら錠を取らずに抜ける
            asked = True
            for thread in workers:
                if thread.ident is not None and _running_pip(thread.ident):
                    runtime_module._throw_into(thread.ident, runtime_module._PipCancelled)
        if time.monotonic() > deadline:
            raise AssertionError(f"残ったスレッドが終わらない: {[t.name for t in workers]}")
        threading.Event().wait(0.01)
    assert runtime_module._PIP_HERE.acquire(timeout=max(0.0, deadline - time.monotonic())), (
        "止まった pip が錠を返さない"
    )
    runtime_module._PIP_HERE.release()


@pytest.fixture(autouse=True)
def no_pip_left_behind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """試験どうしで pip の作業スレッドと錠を持ち越させない 本物の PyPI へもつながせない

    混んだ CI で、戻らない pip の試験が待ちきれずに落ちると、残った作業スレッドが次の試験の
    錠の待ちに割り込み、走り終えて pip を ``sys.modules`` から捨てた（Issue #264）
    次の試験が差し替えた偽の pip は捨てた方の部品に付いていたので、次の試験は本物の pip で
    PyPI から ``pkg`` を開発の環境へ入れてしまった ``monkeypatch`` を頼むので、差し替えを
    戻す前に（偽の pip のまま）残った pip が戻るのを待てる ``PIP_NO_INDEX`` は、それでも
    本物の pip が走ったときに外へ取りに行かせない守り
    """
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    before = set(threading.enumerate())
    yield
    _wait_until_the_pip_is_back([t for t in threading.enumerate() if t not in before])


#: 同じプロセスで走らせる道が、偽の pip（``pip._internal.cli.main.main``）に入る前に読む部品
#: ``_no_rustc_probe`` の session と、``run_pip`` の distlib
_PIP_PARTS = (
    "pip._internal.cli.main",
    "pip._internal.network.session",
    "pip._vendor.distlib",
    "pip._vendor.distlib.resources",
)


@pytest.fixture
def pip_loaded() -> None:
    """偽の pip に入る前に読む pip の部品を、試験が待ち始める前に読んでおく

    同じプロセスで走らせる道は、走り終えるたびに pip を ``sys.modules`` から捨てる
    （``runtime._forget_pip``） 読んでおかないと、作業スレッドは偽の pip に入る前に
    session（urllib3・rich など）を読み直し、混んだ CI ではそれだけで待ちの 10 秒を超えて
    落ちた（Issue #264） 待つのを偽の pip に入るまでだけにする
    """
    for name in _PIP_PARTS:
        importlib.import_module(name)


@pytest.fixture
def stuck_pip(monkeypatch: pytest.MonkeyPatch, pip_loaded: None) -> Iterator[StuckPip]:
    """呼ぶと戻らない pip 同期の読み書きの中で止まった pip の代わり

    錠の待ちの中で止まるので、投げ込んだ中断の例外も届かない 試験の後で放して、
    作業スレッドが錠と標準出力を返すまで待つ 返さないと、後の試験の pip が錠を待ち続け、
    残った pip がいるとして導入を断られる
    """
    stuck_one = StuckPip(threading.Event(), threading.Event())

    def stuck(arguments: list[str]) -> int:
        stuck_one.entered.set()
        stuck_one.release.wait()
        return 1

    monkeypatch.setattr("pip._internal.cli.main.main", stuck)
    yield stuck_one
    stuck_one.release.set()
    _wait_until_the_pip_is_back()


@pytest.fixture(scope="module")
def builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "build_package", ROOT / "tools" / "build_package.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestTheScriptFolderBesideTheExe:
    def test_it_comes_first_in_the_package(self, frozen: Path) -> None:
        """同梱の見本と、前の版の案内どおりそこへ置いた人のスクリプトを読み続ける

        外すと、置き場を移していない人のスクリプトが更新の前から読まれなくなる
        置き場として案内するのは ``%APPDATA%`` の側（Issue #138）
        """
        assert default_script_roots()[0] == frozen.parent / PORTABLE_SCRIPTS_DIR

    def test_the_readme_points_to_the_folder_an_update_keeps(self, builder: ModuleType) -> None:
        # exe の隣を置き場として案内すると、新しい版へフォルダごと入れ替えた人の
        # スクリプトが消える 案内は入れ替えても残る %APPDATA% の側にする（Issue #138）
        text = builder.README_TEXT
        assert "%APPDATA%\\Sashimono\\scripts" in text
        assert "スクリプトフォルダを開く" in text
        assert "中身が消えます" in text

    def test_it_is_not_looked_at_in_development(self) -> None:
        # 開発環境で .venv の隣を探しに行くと、関係の無いフォルダを読む
        assert app_dir() is None
        assert all(
            root.name != PORTABLE_SCRIPTS_DIR or "Sashimono" in root.parts
            for root in default_script_roots()
        )


class TestPipInsideThePackage:
    """配布版には Python の本体が無い 導入ボタンは exe 自身に pip を走らせる"""

    def test_the_install_button_calls_the_exe_itself(self, frozen: Path) -> None:
        # 導入ボタンが組み立てるコマンド 先頭は exe（ここで受けないと Sashimono が 2 つ立つ）
        from sashimono.runtime import FeaturePack

        command = install_command(FeaturePack(key="x", label="x", required=("pkg",)))
        assert command[:4] == [str(frozen), "-m", "pip", "install"]

    def test_the_install_button_takes_only_wheels(self, frozen: Path) -> None:
        """配布版はソースの形（sdist）を選ばない

        claude-agent-sdk 0.2.163 が sdist だけで出ていた日に、0.1.0 の zip の導入ボタンが
        それを選び、pip が組むために Sashimono.exe で子を立て、編集画面が裏で立って導入が
        終わらなかった wheel に絞れば wheel のある一番新しい版を選ぶ
        """
        from sashimono.runtime import FeaturePack

        command = install_command(FeaturePack(key="x", label="x", required=("pkg",)))
        index = command.index("--only-binary")
        assert command[index + 1] == ":all:"
        assert index < command.index("pkg")

    def test_development_may_build_from_source(self) -> None:
        """開発の環境の pip は本物の Python で動き、組む道具もあるので絞らない"""
        from sashimono.runtime import FeaturePack

        command = install_command(FeaturePack(key="x", label="x", required=("pkg",)))
        assert "--only-binary" not in command

    def test_the_exe_hands_it_to_pip(self, frozen: Path) -> None:
        # exe -m pip の後ろを pip への引数として返せないと、導入ボタンが exe 自身を子として起こし
        # （0.1.3 で Defender に消された流れ）、手で打った Sashimono.exe -m pip は編集画面を立てる
        assert pip_arguments([str(frozen), "-m", "pip", "install", "pkg"]) == ["install", "pkg"]

    def test_an_ordinary_start_is_not_taken_for_pip(self, frozen: Path) -> None:
        """プロジェクトを開く起動（``Sashimono.exe 作品.sme``）を pip と取り違えない"""
        assert pip_arguments([str(frozen), "作品.sme"]) is None

    def test_development_leaves_it_to_python(self) -> None:
        """開発環境の ``sys.executable`` は本物の Python なので、こちらは受けない

        受けると、``python -m sashimono -m pip`` のような書き方まで pip に回る
        """
        assert pip_arguments(["python", "-m", "pip", "list"]) is None

    def test_main_runs_pip_instead_of_the_window(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """窓を作る前に pip へ渡す 窓を作ってからだと、導入のたびに窓が開く"""
        called: list[list[str]] = []

        def fake_pip(arguments: list[str]) -> int:
            called.append(arguments)
            return 0

        monkeypatch.setattr("pip._internal.cli.main.main", fake_pip)
        assert main([str(frozen), "-m", "pip", "--version"]) == 0
        assert called == [["--version"]]

    def test_distlib_learns_how_to_find_its_parts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """pip の中の distlib に、配布版の読み込み方式でも部品を探せるよう教える

        教えないと ``pip install`` が「Unable to locate finder」で落ちる
        ``pip --version`` は部品を探さないので通ってしまい、ここまで気づけなかった
        （配布版で実際に入れてみて見つかった）
        """
        from pip._vendor import distlib
        from pip._vendor.distlib import resources

        class FrozenLoader:
            """PyInstaller の読み込み方式の代わり distlib の一覧に無い型"""

        monkeypatch.setattr(distlib, "__loader__", FrozenLoader(), raising=False)
        monkeypatch.setattr("pip._internal.cli.main.main", lambda arguments: 0)
        # 試験のあとに登録を残さない 残すと、ほかの試験が別の探し方で動く
        registry = resources._finder_registry
        monkeypatch.setattr(resources, "_finder_registry", dict(registry))

        assert run_pip(["--version"]) == 0
        assert resources._finder_registry.get(FrozenLoader) is resources.ResourceFinder


@pytest.mark.usefixtures("pip_loaded")
class TestPipRunsInsideTheApp:
    """配布版の導入は、exe が自分自身を子として起こさず、このプロセスの中で pip を走らせる

    0.1.3 は導入のたびに exe が自分を ``-m pip`` で子として起こし、子が PyPI から落とした物を
    書き込んだ 利用者の機械の Windows Defender はこの流れの途中で exe を
    ``Trojan:Win32/Bearfoos.A!ml`` と見て消した
    """

    @pytest.fixture
    def pack(self) -> FeaturePack:
        return FeaturePack(key="x", label="x", required=("pkg",))

    def test_the_install_button_does_not_start_a_child(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch, pack: FeaturePack
    ) -> None:
        """導入ボタンのコマンド（exe -m pip）は子を起こさずに pip へ渡す"""
        called: list[list[str]] = []

        def fake_pip(arguments: list[str]) -> int:
            called.append(list(arguments))
            print("Successfully installed pkg")
            return 0

        _refuse_children(monkeypatch)
        monkeypatch.setattr("pip._internal.cli.main.main", fake_pip)
        lines: list[str] = []
        command = install_command(pack)
        assert install_runtime(pack, command=command, on_output=lines.append) == 0
        assert called == [[*_HERE_OPTIONS, *command[3:]]]
        # pip の出力は今までどおり 1 行ずつ導入の欄へ届く
        assert "Successfully installed pkg" in lines

    def test_another_program_still_runs_as_a_child(self, frozen: Path) -> None:
        """exe 自身の pip ではないコマンドは、頼まれたとおり子で走らせる"""
        lines: list[str] = []
        code = install_runtime(command=[REAL_PYTHON, "-c", "print('子')"], on_output=lines.append)
        assert code == 0
        assert lines[1:] == ["子"]

    def test_a_stuck_pip_does_not_hold_the_install_button(
        self,
        frozen: Path,
        stuck_pip: StuckPip,
        monkeypatch: pytest.MonkeyPatch,
        pack: FeaturePack,
    ) -> None:
        """導入ボタンの中断は、pip が同期の読み書きの中で戻らなくても少し待って返る

        返らないと、導入の欄は「中断しています」のまま、閉じることも入れ直すこともできない
        返すときは普通の失敗と分ける（PIP_LEFT_RUNNING） 残った pip は錠と標準出力を
        握ったままなので、戻るまで次の導入をさせない 戻れば入れ直せる
        """
        monkeypatch.setattr(runtime_module, "_CANCEL_GRACE_SECONDS", 0.3)
        lines: list[str] = []
        codes: list[int] = []
        asked = threading.Event()
        worker = threading.Thread(
            target=lambda: codes.append(
                install_runtime(
                    pack,
                    command=install_command(pack),
                    on_output=lines.append,
                    should_cancel=asked.is_set,
                )
            ),
            daemon=True,
        )
        worker.start()
        assert stuck_pip.entered.wait(10.0)
        asked.set()
        worker.join(timeout=10.0)
        assert not worker.is_alive(), "戻らない pip を待ち続け、導入の欄が返らない"
        assert codes == [runtime_module.PIP_LEFT_RUNNING]
        assert any("戻らない" in line for line in lines)
        assert runtime_module.pip_left_running()
        # 残っている間の導入は走らせずに断る 錠を待つだけの導入を始めない
        again: list[str] = []
        assert runtime_module.run_pip_in_worker(["install"], on_output=again.append) == (
            runtime_module.PIP_LEFT_RUNNING
        )
        assert again == [runtime_module.LEFT_RUNNING_NOTE]
        # 戻れば入れ直せる
        stuck_pip.release.set()
        _wait_until_the_pip_is_back()
        assert not runtime_module.pip_left_running()

    def test_a_pip_crash_is_a_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """pip が中で落ちても、導入の作業スレッドごと落とさず、失敗の終了コードで返す

        受けないと例外がスレッドを抜け、導入の欄は導入中のまま止まる
        """

        def broken(arguments: list[str]) -> int:
            raise RuntimeError("部品が欠けた")

        monkeypatch.setattr("pip._internal.cli.main.main", broken)
        lines: list[str] = []
        assert run_pip_here(["install", "pkg"], on_output=lines.append) != 0
        assert any("部品が欠けた" in line for line in lines)

    @pytest.mark.parametrize(("exit_code", "expected"), [(2, 2), ("読めない引数", 1)])
    def test_pip_leaving_with_exit_is_a_failure(
        self, monkeypatch: pytest.MonkeyPatch, exit_code: object, expected: int
    ) -> None:
        """pip は引数が読めないと sys.exit で抜ける 同じプロセスなので受けて終了コードにする"""

        def leave(arguments: list[str]) -> int:
            raise SystemExit(exit_code)

        monkeypatch.setattr("pip._internal.cli.main.main", leave)
        assert run_pip_here(["install"]) == expected

    def test_a_failing_pip_is_a_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # pip の失敗を 0 で返すと、入らなかった機能に入れ終えた印を書き、
        # 導入の欄に「導入が完了しました」と出る
        monkeypatch.setattr("pip._internal.cli.main.main", lambda arguments: 1)
        assert run_pip_here(["install", "pkg"]) == 1

    def test_a_silent_pip_can_be_cancelled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """黙って落としている pip も、中断を頼めば止まる

        子なら止めれば済んだ 同じプロセスでは作業スレッドへ投げ込まないと、閉じるボタンを
        押しても導入が終わらない
        """
        started = threading.Event()

        def silent(arguments: list[str]) -> int:
            started.set()
            for _ in range(6000):
                threading.Event().wait(0.01)
            return 0

        monkeypatch.setattr("pip._internal.cli.main.main", silent)
        lines: list[str] = []
        codes: list[int] = []
        asked = threading.Event()

        def run() -> None:
            codes.append(
                run_pip_here(["install", "pkg"], on_output=lines.append, should_cancel=asked.is_set)
            )

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        assert started.wait(10.0)
        asked.set()
        worker.join(timeout=15.0)
        assert not worker.is_alive(), "中断を頼んでも導入が終わらない"
        assert codes and codes[0] != 0
        assert lines[-1] == "中断した"

    def test_the_process_is_put_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """pip が書き換えるプロセス全体の物を戻す

        pip は 1 回で終わるプロセスのつもりで、logging の根の出力先・警告の出し方・
        環境変数を書き換えて戻さない 戻さないと、導入の後も編集画面のログや警告が
        もう誰も読まない pip の出力先へ流れる
        """
        import logging
        import warnings

        root = logging.getLogger()
        handlers = list(root.handlers)
        showwarning = warnings.showwarning
        stdout = sys.stdout
        monkeypatch.delenv("PIP_NO_INPUT", raising=False)

        def rude(arguments: list[str]) -> int:
            root.handlers[:] = [logging.StreamHandler(sys.stdout)]
            warnings.showwarning = lambda *_args, **_kwargs: None
            os.environ["PIP_NO_INPUT"] = "1"
            return 0

        monkeypatch.setattr("pip._internal.cli.main.main", rude)
        assert run_pip_here(["install", "pkg"]) == 0
        assert root.handlers == handlers
        assert warnings.showwarning is showwarning
        assert sys.stdout is stdout
        assert "PIP_NO_INPUT" not in os.environ

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="Linux の pip は名乗りを作るときに distro が lsb_release と uname を子で起こす"
        " 子を起こさない約束は配る Windows の exe の物",
    )
    def test_pip_does_not_start_rustc_for_its_user_agent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """pip は名乗りを作るときに PATH の rustc を子として起こす 同じプロセスで走らせても
        子が立つ（Rust を入れた機械で確かめたら exe の子として 2 回立った）ので止める
        """
        # どの機械でも rustc が見つかる状態を作る 止めなければ下で子を起こして落ちる
        rustc = tmp_path / "rustc.exe"
        rustc.write_bytes(b"")
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
        agents: list[str] = []

        def ask_for_the_name(arguments: list[str]) -> int:
            from pip._internal.network.session import user_agent

            agents.append(user_agent())
            return 0

        tried = _refuse_children(monkeypatch)
        monkeypatch.setattr("pip._internal.cli.main.main", ask_for_the_name)
        assert run_pip_here(["install", "pkg"]) == 0
        assert agents and "rustc_version" not in agents[0]
        assert tried == []

    def test_other_threads_do_not_write_into_the_install_log(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pip の間にほかのスレッドが書いた物は導入のログへ混ぜない 標準出力はプロセスに 1 つ"""

        def pip_and_a_neighbour(arguments: list[str]) -> int:
            neighbour = threading.Thread(target=print, args=("再生の行",))
            neighbour.start()
            neighbour.join()
            print("pip の行")
            return 0

        monkeypatch.setattr("pip._internal.cli.main.main", pip_and_a_neighbour)
        lines: list[str] = []
        assert run_pip_here(["install", "pkg"], on_output=lines.append) == 0
        assert lines == ["pip の行"]

    @staticmethod
    def _forget_attr(monkeypatch: pytest.MonkeyPatch) -> None:
        """この試験の間だけ ``attr`` と ``attrs`` を読んでいない状態にする 終われば戻る"""
        for name in list(sys.modules):
            if name.partition(".")[0] in ("attr", "attrs"):
                monkeypatch.delitem(sys.modules, name)

    def test_the_attr_that_pip_read_does_not_stay(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """壊れると、pip の表示の部品が読んだ同梱の古い ``attr`` が残り、入れたばかりの新しい
        ``attrs`` と混ざって、AI 連携を入れた直後の読み込みが落ちる（attrs 26.2.0 の日に起きた）
        """
        bundled, installed = tmp_path / "同梱", tmp_path / "導入先"
        for place, body in ((bundled, "OLD = 1"), (installed, "OLD = 1\nKW_ONLY = 2")):
            (place / "attr").mkdir(parents=True)
            (place / "attr" / "__init__.py").write_text(body, encoding="utf-8")
        (installed / "attrs.py").write_text("from attr import KW_ONLY", encoding="utf-8")
        self._forget_attr(monkeypatch)
        monkeypatch.setattr(sys, "path", [str(bundled), *sys.path])

        def reads_attr(arguments: list[str]) -> int:
            importlib.import_module("attr")
            return 0

        monkeypatch.setattr("pip._internal.cli.main.main", reads_attr)
        try:
            assert run_pip_here(["install", "pkg"]) == 0
            assert "attr" not in sys.modules
            monkeypatch.setattr(sys, "path", [str(installed), *sys.path])
            importlib.invalidate_caches()
            assert importlib.import_module("attrs").KW_ONLY == 2
        finally:
            # 偽の部品を残すと、後の試験が本物の代わりに読む
            for name in ("attr", "attrs"):
                sys.modules.pop(name, None)

    def test_an_attr_read_before_pip_is_left_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 壊れると、もう使っている ``attr`` を捨て、次に読んだ物と型が食い違う
        self._forget_attr(monkeypatch)
        mine = types.ModuleType("attr")
        monkeypatch.setitem(sys.modules, "attr", mine)
        monkeypatch.setattr("pip._internal.cli.main.main", lambda _arguments: 0)
        assert run_pip_here(["install", "pkg"]) == 0
        assert sys.modules["attr"] is mine


class TestTheSelfCheck:
    # 描く・書き出す項目は OpenGL 4.1 が要る GPU の無い CI では飛ばす
    # （自己診断そのものは動くが、その 2 項目が NG になるのは正しい結果）
    @pytest.mark.usefixtures("gpu")
    def test_everything_works_here(self) -> None:
        """開発環境では全部動く ここで落ちるなら、配る前から壊れている"""
        results = run_self_check()
        failed = [r for r in results if not r.ok and not r.optional]
        assert failed == [], format_results(results)

    def test_the_flag_reaches_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``--self-check`` は窓を作らずに終わる

        窓を作ると、使う人の機械で確かめてもらうときに、閉じるまで結果が出ない
        """
        monkeypatch.setattr("sashimono.selfcheck.run_self_check", lambda: [CheckResult("x", True)])
        assert main(["sashimono", SELF_CHECK_FLAG]) == 0

    def test_a_project_with_the_flag_is_opened_not_checked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """プロジェクトと一緒に渡されたら、自己診断ではなく開く起動として扱う

        自己診断を優先すると、頼んだプロジェクトが開かずに黙って終わる
        """
        checked: list[bool] = []

        def fake_check() -> int:
            checked.append(True)
            return 0

        monkeypatch.setattr("sashimono.selfcheck.main", fake_check)

        class ReachedTheWindowError(Exception):
            """いつもの起動の最初の段まで来たら止める ここまで来れば開く起動"""

        def stop() -> None:
            raise ReachedTheWindowError

        # main 自身が見ている名前を差し替える ほかの試験がモジュールを読み直すと、
        # 「sashimono.app」という名前の先と、ここで握っている main の先が別物になる
        monkeypatch.setitem(main.__globals__, "activate_runtime", stop)
        with pytest.raises(ReachedTheWindowError):
            main(["sashimono", "作品.sme", SELF_CHECK_FLAG])
        assert checked == []

    def test_a_missing_part_fails_the_whole(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """1 つでも動かなければ終了コード 1 組み立ての道具はこれを見て止まる"""
        monkeypatch.setattr(
            "sashimono.selfcheck.run_self_check",
            lambda: [CheckResult("GL で描く", False, "積み忘れ")],
        )
        assert main(["sashimono", SELF_CHECK_FLAG]) == 1

    def test_an_optional_part_does_not(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """音の出口が無い機械（リモート接続など）でも編集はできる 落とさない"""
        monkeypatch.setattr(
            "sashimono.selfcheck.run_self_check",
            lambda: [CheckResult("音の出口", False, "無い", optional=True)],
        )
        assert main(["sashimono", SELF_CHECK_FLAG]) == 0

    def test_a_failure_says_which_part(self) -> None:
        # どの項目が動かないかが 1 行で分かる 分からないと組み立て直しを繰り返す
        text = format_results([CheckResult("書き出す（FFmpeg）", False, "DLL が無い")])
        assert "[NG] 書き出す（FFmpeg）: DLL が無い" in text


class TestTheZip:
    def test_it_unpacks_into_one_folder(self, builder: ModuleType, tmp_path: Path) -> None:
        """展開すると ``Sashimono\\`` が 1 つできる

        ばらで入れると、展開した場所（デスクトップなど）に部品が散らばる
        """
        bundle = tmp_path / "bundle"
        (bundle / "_internal").mkdir(parents=True)
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        (bundle / "_internal" / "part.dll").write_bytes(b"x")
        builder.assemble(bundle)
        archive = builder.make_zip(bundle, tmp_path / "out.zip")
        with zipfile.ZipFile(archive) as opened:
            names = opened.namelist()
        # 一番上に置くのは入れ方の説明 1 つだけ（#485）
        assert all(
            name.startswith("Sashimono/") for name in names if name != builder.INSTALL_NOTE_NAME
        )
        assert "Sashimono/Sashimono.exe" in names

    def test_the_install_note_is_on_top(self, builder: ModuleType, tmp_path: Path) -> None:
        """exe だけを取り出すと隣の _internal の Python が読めず、アプリより前で止まる（#485）
        zip を開いた所に注意が無いと、README も Wiki も開かない人に届かない"""
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        builder.assemble(bundle)
        archive = builder.make_zip(bundle, tmp_path / "out.zip")
        with zipfile.ZipFile(archive) as opened:
            text = opened.read(builder.INSTALL_NOTE_NAME).decode("utf-8")
        assert text == builder.INSTALL_NOTE_TEXT
        # エラーの文言で見比べられるよう、この版の DLL の名前と文言の頭を載せる
        assert "Failed to load Python DLL" in text
        assert f"python{sys.version_info.major}{sys.version_info.minor}.dll" in text
        assert "_internal" in text and "OneDrive" in text

    def test_the_check_finds_a_missing_or_old_install_note(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """zip から確かめる段で見ないと、作り方を変えた日に黙って説明が抜ける"""
        assert builder.install_note_failures(tmp_path) == [
            f"zip の一番上に {builder.INSTALL_NOTE_NAME} が無い"
        ]
        (tmp_path / builder.INSTALL_NOTE_NAME).write_text("前の版の説明", encoding="utf-8")
        assert builder.install_note_failures(tmp_path) == [
            f"zip の一番上の {builder.INSTALL_NOTE_NAME} の中身が違う"
        ]
        (tmp_path / builder.INSTALL_NOTE_NAME).write_text(
            builder.INSTALL_NOTE_TEXT, encoding="utf-8"
        )
        assert builder.install_note_failures(tmp_path) == []

    def test_the_update_still_finds_the_folder(self, builder: ModuleType, tmp_path: Path) -> None:
        """一番上に説明を足しても、自動更新は exe のあるフォルダだけを選ぶ"""
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        builder.assemble(bundle)
        archive = builder.make_zip(bundle, tmp_path / "out.zip")
        folder = extract_package(archive, tmp_path / "unpacked")
        assert folder.name == "Sashimono" and (folder / "Sashimono.exe").is_file()

    def test_the_script_folder_is_already_there(self, builder: ModuleType, tmp_path: Path) -> None:
        """空でも置き場を作っておく 無いと、どこへ置けばいいのかが分からない

        zip は空のフォルダを持てないので、説明書きを 1 つ入れて残す
        """
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        builder.assemble(bundle)
        archive = builder.make_zip(bundle, tmp_path / "out.zip")
        with zipfile.ZipFile(archive) as opened:
            assert f"Sashimono/{PORTABLE_SCRIPTS_DIR}/README.txt" in opened.namelist()

    def test_an_unfinished_zip_is_not_left_as_the_real_one(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """途中で止まった zip を完成品と取り違えない"""
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")

        def broken(self: zipfile.ZipFile, *args: object, **kwargs: object) -> None:
            raise OSError("書けない")

        monkeypatch.setattr(zipfile.ZipFile, "write", broken)
        with pytest.raises(OSError):
            builder.make_zip(bundle, tmp_path / "out.zip")
        assert not (tmp_path / "out.zip").exists()
        # 書きかけも残さない 100 MB ずつ溜まるうえ、手で配るときに紛れる
        assert list(tmp_path.glob("*.writing")) == []

    def test_a_failed_rename_leaves_nothing_behind(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """書き終えても、名前を付けられなければ書いた物を残さない

        そこで残すと、書き終えた 100 MB がそのまま溜まる
        """
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        target = tmp_path / "out.zip"

        def locked(self: Path, other: Path) -> Path:
            raise PermissionError("使用中")

        monkeypatch.setattr(Path, "replace", locked)
        with pytest.raises(PermissionError):
            builder.make_zip(bundle, target)
        assert list(tmp_path.glob("*.writing")) == []

    def test_the_previous_zip_does_not_survive_a_failure(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """前の組み立ての zip を、今回の版の名前で残さない

        今回が途中で落ちたときに前の物が残ると、新しい物と取り違えて配る
        """
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        target = tmp_path / "out.zip"
        target.write_bytes(b"previous build")

        def broken(self: zipfile.ZipFile, *args: object, **kwargs: object) -> None:
            raise OSError("書けない")

        monkeypatch.setattr(zipfile.ZipFile, "write", broken)
        with pytest.raises(OSError):
            builder.make_zip(bundle, target)
        assert not target.exists(), "前の組み立ての zip が今回の名前で残っている"

    def test_the_check_does_not_borrow_the_developers_path(self, builder: ModuleType) -> None:
        """確かめるときは開発機の PATH を使わない

        開発機の PATH には Python や FFmpeg が載っている 残すと、zip に
        積み忘れた DLL をそちらから拾って通ってしまう
        """
        environment = builder.minimal_environment(
            {"PATH": r"C:\Python314;C:\ffmpeg\bin", "SystemRoot": r"C:\Windows", "TEMP": "t"}
        )
        assert "Python" not in environment["PATH"]
        assert "ffmpeg" not in environment["PATH"]
        assert environment["SYSTEMROOT"] == r"C:\Windows"

    def test_the_optional_features_are_left_out(self, builder: ModuleType) -> None:
        """字幕起こしと AI 連携は積まない 開発機に入っていると拾われて 2 GB を超える"""
        arguments = builder.pyinstaller_arguments(Path("w"), Path("d"))
        excluded = {
            arguments[i + 1] for i, value in enumerate(arguments) if value == "--exclude-module"
        }
        assert {"faster_whisper", "claude_agent_sdk"} <= excluded

    def test_pywin32_is_left_out_on_any_machine(self, builder: ModuleType) -> None:
        """pywin32 は組む機械に入っていても積まない

        開発の .venv（AI 連携の依存で入っている）で組むと logging.handlers と numpy.testing から
        拾われ、DLL を探す道へ足す差し込みまで積まれた その zip でだけ AI 連携が動き、
        CI（pywin32 が無い）で組んで配った 0.1.0 の zip では動かないことを確かめで見落とした
        """
        arguments = builder.pyinstaller_arguments(Path("w"), Path("d"))
        excluded = _values(arguments, "--exclude-module")
        assert {"pywintypes", "pythoncom", "win32api", "win32evtlogutil", "win32pdh"} <= excluded

    def test_the_old_numpy_entrance_is_kept_for_opencv(self, builder: ModuleType) -> None:
        """後から入れる OpenCV（RapidOCR #324）が読む numpy の古い入口を積む

        積まないと、飾った文字の読み取りを入れた人の配布版で ``import cv2`` が
        ``No module named 'numpy.core.multiarray'`` で落ち、RapidOCR が 1 つも読めない
        （CI の clean-machine の --add-on-check で落ちた）
        """
        arguments = builder.pyinstaller_arguments(Path("w"), Path("d"))
        hidden = _values(arguments, "--hidden-import")
        assert "numpy.core.multiarray" in hidden
        assert "numpy.core._multiarray_umath" in hidden

    def test_the_dynamically_loaded_parts_are_collected(self, builder: ModuleType) -> None:
        """名前で読む部品はまとめて積む

        lupa は Lua の実体を名前で選び（``lupa.lua51``）、pip は導入ボタンが使う
        PyInstaller は名前で読む import を辿れないので、積み忘れても組み立ては通る
        """
        arguments = builder.pyinstaller_arguments(Path("w"), Path("d"))
        collected = {
            arguments[i + 1] for i, value in enumerate(arguments) if value == "--collect-all"
        }
        assert {"lupa", "pip"} <= collected


def _listing(*names: str) -> str:
    """いま入っている版で書いた一覧（THIRD_PARTY_NOTICES.md の表の形）

    試験を走らせる機械の版で書く リポジトリの一覧の版で比べると、CI が新しい版を
    入れた日に、写しを集める試験まで落ちる
    """
    import importlib.metadata

    return "".join(f"| `{name}` | {importlib.metadata.version(name)} |\n" for name in names)


class TestTheNotices:
    """配る zip は GPL の部品（x264・x265）を積むので、全体を GPL の条件で配る

    使用許諾の全文と、部品ごとの一覧・ソースの入手先を一緒に渡さなければならない
    欠けていても zip は作れて動くので、道具の側で止める
    """

    def test_the_zip_carries_the_notices(self, builder: ModuleType, tmp_path: Path) -> None:
        # 使用許諾の全文と一覧が zip から抜けると、GPL の部品（x264・x265）を条件の文書無しで配る
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        builder.assemble(bundle)
        archive = builder.make_zip(bundle, tmp_path / "out.zip")
        with zipfile.ZipFile(archive) as opened:
            names = set(opened.namelist())
        assert "Sashimono/THIRD_PARTY_NOTICES.txt" in names
        assert "Sashimono/LICENSE.txt" in names
        for text in ("GPL-2.0.txt", "GPL-3.0.txt", "LGPL-2.1.txt", "LGPL-3.0.txt"):
            assert f"Sashimono/licenses/{text}" in names, f"{text} の全文が zip に無い"

    def test_the_dll_licenses_the_wheel_lacks_go_in(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """PyAV の wheel の DLL と LuaJIT の写しは、リポジトリに置いた物を zip へ入れる

        wheel が写しを持っていないので、dist-info から集めるだけでは入らない
        BSD や MIT もバイナリと一緒に表記を渡す条件なので、欠けたまま配れない
        """
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        builder.assemble(bundle)
        archive = builder.make_zip(bundle, tmp_path / "out.zip")
        with zipfile.ZipFile(archive) as opened:
            names = set(opened.namelist())
        for copy in (
            "ffmpeg-8.1.2/LICENSE.md",
            "x264-b35605ac/COPYING",
            "x265-4.2/COPYING",
            "dav1d-1.5.3/COPYING",
            "opus-1.6.1/COPYING",
            "SVT-AV1-4.1.0/LICENSE.md",
            "libvpx-1.16.0/LICENSE",
            "libwebp-1.6.0/COPYING",
            "libvpl-2.16.0/LICENSE",
            "lame-3.100/COPYING",
            "opencore-amr-0.1.6/LICENSE",
            "zlib-1.3.2/LICENSE",
            "libiconv-1.19/COPYING.LIB",
            "gcc-16.1.0/COPYING.RUNTIME",
            "winpthreads-mingw-w64-14.0.0/COPYING",
            "LuaJIT-2.0-e4c7d8b3/COPYRIGHT",
            "LuaJIT-2.1-18b087cd/COPYRIGHT",
        ):
            assert f"Sashimono/licenses/{copy}" in names, f"{copy} が zip に無い"
        # zip から確かめる段も、リポジトリに置いた写しを全部見本にする
        assert "x264-b35605ac/COPYING" in builder.repository_license_files()

    def test_the_gnu_texts_are_the_real_ones(self) -> None:
        # 名前だけの空のファイルや別の版の全文を置いても、有無の確認は通ってしまう
        for name, title, version in (
            ("GPL-2.0.txt", "GNU GENERAL PUBLIC LICENSE", "Version 2, June 1991"),
            ("GPL-3.0.txt", "GNU GENERAL PUBLIC LICENSE", "Version 3, 29 June 2007"),
            ("LGPL-2.1.txt", "GNU LESSER GENERAL PUBLIC LICENSE", "Version 2.1, February 1999"),
            ("LGPL-3.0.txt", "GNU LESSER GENERAL PUBLIC LICENSE", "Version 3, 29 June 2007"),
        ):
            head = (ROOT / "licenses" / name).read_text(encoding="utf-8")[:200]
            assert title in head and version in head, name

    def test_the_gnu_texts_are_whole(self) -> None:
        """全文が 1 文字も欠けていない（FSF の配る全文と sha256 が同じ）

        見出しだけを見ると、途中で切れた全文でも通って zip に入る
        """
        expected = {
            "GPL-2.0.txt": "edaef632cbb643e4e7a221717a6c441a4c1a7c918e6e4d56debc3d8739b233f6",
            "GPL-3.0.txt": "3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986",
            "LGPL-2.1.txt": "20e50fe7aae3e56378ebf0417d9de904f55a0e61e4df315333e632a4d3555d95",
            "LGPL-3.0.txt": "da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768",
        }
        for name, digest in expected.items():
            # 改行は LF にそろえて比べる リポジトリは LF で持つが、Windows で取り出すと
            # 設定によって CRLF になる（CI の取り出しがそうだった） 文面は同じ
            data = (ROOT / "licenses" / name).read_bytes().replace(b"\r\n", b"\n")
            assert hashlib.sha256(data).hexdigest() == digest, name

    def test_a_bundled_package_brings_its_license(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """積んだファイルから包みを辿り、その包みの写しを集める

        包みの名前を決め打ちで持つと、組み立てる機械に入っている包みが変わったとき
        （PyInstaller は入っていれば拾う）に写しの無い物を黙って配る
        """
        import numpy

        problems = builder.collect_licenses(
            tmp_path, [Path(numpy.__file__)], (), notices=_listing("numpy", "pyinstaller")
        )
        assert not [p for p in problems if "numpy" in p], problems
        copied = tmp_path / "licenses" / f"numpy-{numpy.__version__}" / "LICENSE.txt"
        assert copied.is_file(), "numpy の使用許諾の写しが集まっていない"

    def test_a_file_from_nowhere_stops_it(self, builder: ModuleType, tmp_path: Path) -> None:
        """開発機の PATH から拾った DLL のように、どの包みの物でもないファイルは止める

        どの使用許諾で配るのか決められない 実際に Git for Windows の OpenSSL が
        積まれていた
        """
        stray = tmp_path / "elsewhere" / "libssl-3-x64.dll"
        problems = builder.collect_licenses(tmp_path / "bundle", [stray], ())
        assert any("libssl-3-x64.dll" in p for p in problems), problems

    def test_sashimonos_own_files_are_not_taken_for_strays(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """Sashimono 自身のソースは出どころの分からない物として止めない

        止めると、正しい組み立てでも毎回 zip を作れなくなる
        """
        own = ROOT / "src" / "sashimono" / "__init__.py"
        problems = builder.collect_licenses(tmp_path, [own], (ROOT / "src",))
        assert not [p for p in problems if "__init__.py" in p], problems

    def test_a_package_without_a_license_file_stops_it(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写しを持たない包みは、一覧に書いたうえで名指しで許した物だけ通す

        包みは手で作る 入っている実物（PyOpenGL）で試すと、4.0 から写しを持つように
        なったので、新しい版を入れた CI で許す側も断る側も確かめられなくなる
        """
        distribution = _distribution(tmp_path / "info", [], [])
        source = tmp_path / "sample" / "__init__.py"
        owners = {builder._key(source): distribution}
        listing = "| `sample` | 1.0 |\n" + _listing("pyinstaller")

        monkeypatch.setattr(builder, "WITHOUT_LICENSE_FILES", frozenset({"sample"}))
        allowed = builder.collect_licenses(
            tmp_path / "a", [source], (), owners=owners, notices=listing
        )
        assert not [p for p in allowed if "sample" in p], allowed

        monkeypatch.setattr(builder, "WITHOUT_LICENSE_FILES", frozenset())
        refused = builder.collect_licenses(
            tmp_path / "b", [source], (), owners=owners, notices=listing
        )
        assert any("sample" in p and "写し" in p for p in refused), refused

    def test_a_package_missing_from_the_list_stops_it(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        # 一覧に無い包みは、ソースの入手先も書いていない
        import numpy

        problems = builder.collect_licenses(tmp_path, [Path(numpy.__file__)], (), notices="")
        assert any("numpy" in p and "一覧" in p for p in problems), problems

    def test_the_list_names_what_the_real_build_bundled(self, builder: ModuleType) -> None:
        """開発機の組み立てで数えた包みが、一覧に全部載っている

        一覧に無い包みがあると、組み立ての最後で止まって zip を作れない
        """
        listed = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8").lower()
        for name in (
            "PySide6_Essentials",
            "PySide6_Addons",
            "shiboken6",
            "av",
            "numpy",
            "lupa",
            "PyOpenGL",
            "sounddevice",
            "pip",
            "pyinstaller",
            # HTTP の API（#507）の部品 載せ忘れると、依存に足しただけで組み立てが止まる
            "fastapi",
            "starlette",
            "uvicorn",
            "pydantic",
            "pydantic_core",
            "anyio",
        ):
            assert f"`{name.lower()}`" in listed, name
        # mcp（後から入れる AI 連携）も使う部品は下まで積む 本体の受け口が読む分だけだと、
        # mcp が読む部品が欠けて AI 連携の import が落ちる
        for shared in ("pydantic", "pydantic_core", "starlette", "uvicorn", "anyio"):
            assert shared in builder.SHARED_WITH_ADD_ONS, shared

    def test_the_record_includes_the_archive(self, builder: ModuleType, tmp_path: Path) -> None:
        """exe の中の書庫（PYZ）に入った純 Python の包みも数える

        exe の隣のフォルダだけを見ると、pip や setuptools の写しを集め損ねる
        """
        (tmp_path / "COLLECT-00.toc").write_text(
            repr(([("Sashimono.exe", r"C:\work\Sashimono.exe", "EXECUTABLE")],)), encoding="utf-8"
        )
        (tmp_path / "PYZ-00.toc").write_text(
            repr(
                (
                    r"C:\work\PYZ-00.pyz",
                    [
                        ("pip", r"C:\venv\pip\__init__.py", "PYMODULE"),
                        ("ns", "-", "PYMODULE"),
                    ],
                )
            ),
            encoding="utf-8",
        )
        assert builder.bundled_sources(tmp_path) == [
            Path(r"C:\work\Sashimono.exe"),
            Path(r"C:\venv\pip\__init__.py"),
        ]

    def test_the_unpacked_zip_is_checked(self, builder: ModuleType, tmp_path: Path) -> None:
        """zip から確かめる段でも見る 途中の段を飛ばしても zip は作れてしまう"""
        home = tmp_path / "Sashimono"
        home.mkdir()
        missing = builder.missing_notices(home)
        assert "THIRD_PARTY_NOTICES.txt" in missing
        assert "licenses/GPL-3.0.txt" in missing

        # 組み立てと同じ順（写しを集めてから説明書きと全文を置く）
        builder.collect_licenses(home, [], ())
        builder.assemble(home)
        if not (Path(sys.base_prefix) / "LICENSE.txt").exists():
            pytest.skip("この Python には LICENSE.txt が無い")
        assert builder.missing_notices(home) == []

    def test_the_build_does_not_see_the_developers_path(
        self, builder: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """組み立てる間は PATH を Windows の分にし、終わったら戻す

        戻さないと、そのあとの zip の確認や後続の処理が別の PATH で動く
        """
        developer = r"C:\Program Files\Git\mingw64\bin;C:\Windows\System32"
        monkeypatch.setenv("PATH", developer)
        with builder._without_developer_path():
            assert "Git" not in os.environ["PATH"]
        assert os.environ["PATH"] == developer


def _distribution(root: Path, declared: list[str], present: list[str]) -> object:
    """dist-info を手で作った包み ``declared`` を METADATA に書き、``present`` だけ置く"""
    import importlib.metadata

    info = root / "sample-1.0.dist-info"
    (info / "licenses").mkdir(parents=True)
    metadata = "Metadata-Version: 2.4\nName: sample\nVersion: 1.0\n"
    metadata += "".join(f"License-File: {name}\n" for name in declared)
    (info / "METADATA").write_text(metadata, encoding="utf-8")
    record = ["sample-1.0.dist-info/METADATA,,"]
    for name in present:
        (info / "licenses" / name).write_text("license text", encoding="utf-8")
        record.append(f"sample-1.0.dist-info/licenses/{name},,")
    (info / "RECORD").write_text("\n".join(record) + "\n", encoding="utf-8")
    return importlib.metadata.PathDistribution(info)


class TestTheNoticesStayExact:
    """一覧と写しが、実際に積んだ物と食い違わない"""

    def test_a_declared_license_that_is_missing_stops_it(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """包みが書いている写しが 1 つでも無ければ止める

        1 つ見つかれば良しとすると、写しの欠けた一式を黙って配る
        """
        distribution = _distribution(tmp_path, ["LICENSE", "NOTICE"], ["LICENSE"])
        found, missing = builder.license_files(distribution)
        assert [name for name, _ in found] == ["LICENSE"]
        assert missing == ["NOTICE"]

        source = tmp_path / "sample" / "__init__.py"
        owners = {builder._key(source): distribution}
        problems = builder.collect_licenses(
            tmp_path / "bundle", [source], (), owners=owners, notices="| `sample` | 1.0 |\n"
        )
        assert any("NOTICE" in p for p in problems), problems

    def test_a_version_the_list_does_not_have_stops_it(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """積んだ版と一覧の版が違えば止める

        依存は下限だけで指定しているので、新しい版が黙って入る 一覧の版と使用許諾が
        古いまま配ることになる
        """
        distribution = _distribution(tmp_path, ["LICENSE"], ["LICENSE"])
        source = tmp_path / "sample" / "__init__.py"
        problems = builder.collect_licenses(
            tmp_path / "bundle",
            [source],
            (),
            owners={builder._key(source): distribution},
            notices="| `sample` | 0.9 |\n",
        )
        assert any("0.9" in p and "1.0" in p for p in problems), problems

    def test_the_name_may_be_spelled_either_way(self, builder: ModuleType) -> None:
        """``PySide6-Essentials`` と ``PySide6_Essentials`` は同じ包み

        揃えないと、一覧に載っているのに「一覧に無い」と言って止まる
        """
        listed = builder.listed_versions("| `PySide6_Essentials` | 6.11.2 | LGPL |\n")
        assert listed[builder.canonical_name("PySide6-Essentials")] == "6.11.2"

    def test_the_real_list_is_read(self, builder: ModuleType) -> None:
        # リポジトリの一覧の表が読めること 読めないと、どの包みも「一覧に無い」になる
        notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        listed = builder.listed_versions(notices)
        assert listed["numpy"] == "2.5.3"
        assert listed["av"] == "18.1.0"
        assert listed["pyside6-essentials"] == "6.11.2"


class TestNativeLicenses:
    """wheel の中の DLL（PyAV の av.libs、lupa の LuaJIT）には、リポジトリの写しが要る"""

    def test_the_version_and_mark_are_stripped(self, builder: ModuleType) -> None:
        # 版の番号や delvewheel の印が残ると表の名前と合わず、積んだ DLL がどれも
        # 「使用許諾の写しが決まっていない」となって組み立てが止まる
        assert builder.native_base_name("libx264-165-f3a909470ddc2d85ed21eda3d0fb7954.dll") == (
            "libx264"
        )
        assert builder.native_base_name(
            "libopencore-amrnb-0-b8933128305cd084d40426d0d2c0d9ef.dll"
        ) == ("libopencore-amrnb")
        assert builder.native_base_name("libstdc++-6-2d5c346d47ad531ef9f5185db0e8cef3.dll") == (
            "libstdc++"
        )
        assert builder.native_base_name("luajit21.cp314-win_amd64.pyd") == "luajit21"

    def test_known_dlls_pass(self, builder: ModuleType, tmp_path: Path) -> None:
        # 表にある DLL や lupa の Lua 5.x を問題に挙げると、写しのそろった組み立てまで [NG] で止まる
        internal = tmp_path / "_internal"
        (internal / "av.libs").mkdir(parents=True)
        (internal / "lupa").mkdir()
        for name in (
            "avcodec-62-984de33114b7fa384296817dec999c9d.dll",
            "libx265-efe48a158520a59ef99c0a0b3eb835ae.dll",
            "zlib1-79e0c4f9db71cb511398c504b832d395.dll",
        ):
            (internal / "av.libs" / name).write_bytes(b"MZ")
        (internal / "lupa" / "luajit20.cp314-win_amd64.pyd").write_bytes(b"MZ")
        # Lua 5.x の分は lupa 自身の写しにあるので見張らない
        (internal / "lupa" / "lua54.cp314-win_amd64.pyd").write_bytes(b"MZ")
        assert builder.native_license_problems(internal) == []

    def test_a_new_dll_stops_it(self, builder: ModuleType, tmp_path: Path) -> None:
        """PyAV を上げて DLL が増えたら止める 黙って通すと写しの無い部品を配る"""
        internal = tmp_path / "_internal"
        (internal / "av.libs").mkdir(parents=True)
        (internal / "av.libs" / "libaom-3-0123456789abcdef0123456789abcdef.dll").write_bytes(b"MZ")
        problems = builder.native_license_problems(internal)
        assert len(problems) == 1 and "libaom" in problems[0]

    def test_every_listed_copy_is_in_the_repository(self, builder: ModuleType) -> None:
        # 表に書いた写しのフォルダがリポジトリに無いと、その DLL を積む組み立てが
        # 「写し licenses/<フォルダ> が無い」の [NG] で止まる
        for folder in set(builder.NATIVE_LICENSES.values()):
            assert (ROOT / "licenses" / folder).is_dir(), folder


class TestOnlyRecordedFilesGoIn:
    """--skip-build で前の組み立てを使うとき、フォルダに混ざった物を zip に入れない"""

    def _record(self, tmp_path: Path) -> Path:
        record = tmp_path / "record"
        record.mkdir()
        entries = [
            ("Sashimono.exe", r"C:\work\Sashimono.exe", "EXECUTABLE"),
            ("PySide6\\Qt6Core.dll", r"C:\venv\PySide6\Qt6Core.dll", "BINARY"),
        ]
        (record / "COLLECT-00.toc").write_text(repr((entries,)), encoding="utf-8")
        return record

    def test_a_stray_dll_is_found(self, builder: ModuleType, tmp_path: Path) -> None:
        # --skip-build で混ざった DLL を見逃すと、出どころも使用許諾も分からない物を
        # zip に入れて配る
        bundle = tmp_path / "Sashimono"
        (bundle / "_internal" / "PySide6").mkdir(parents=True)
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        (bundle / "_internal" / "PySide6" / "Qt6Core.dll").write_bytes(b"MZ")
        (bundle / "_internal" / "leftover.dll").write_bytes(b"MZ")
        builder.assemble(bundle)
        found = builder.untracked_files(bundle, self._record(tmp_path))
        # 説明書きや写しは記録に無くても入れてよい 混ざった DLL だけを挙げる
        assert found == ["_internal/leftover.dll"]


class TestTheBundleRecord:
    """積んだファイルごとの出どころの記録（部品の一覧 tools/sbom.py の元 #517）"""

    def test_each_placed_file_has_its_owner(self, builder: ModuleType, tmp_path: Path) -> None:
        """出どころを組み立ての記録から書く zip の中身から推すと、当てはめに漏れが出る

        外した部品（記録にあるがフォルダに無い物）はファイルに書かない 包みは写しを集めるのと
        同じく exe の中の書庫（PYZ）の物も数える 数え方が違うと写しのフォルダと食い違う
        """
        import sys

        distribution = _distribution(tmp_path / "venv", ["LICENSE"], ["LICENSE"])
        record = tmp_path / "record"
        record.mkdir()
        python = Path(sys.base_prefix) / "python314.dll"
        gone = tmp_path / "venv" / "sample" / "gone.dll"
        module = tmp_path / "venv" / "sample" / "__init__.py"
        entries = [
            ("Sashimono.exe", str(record / "Sashimono.exe"), "EXECUTABLE"),
            ("python314.dll", str(python), "BINARY"),
            ("sample\\gone.dll", str(gone), "BINARY"),
        ]
        (record / "COLLECT-00.toc").write_text(repr((entries,)), encoding="utf-8")
        pyz = (str(record / "PYZ-00.pyz"), [("sample", str(module), "PYMODULE")])
        (record / "PYZ-00.toc").write_text(repr(pyz), encoding="utf-8")
        bundle = tmp_path / "Sashimono"
        (bundle / "_internal").mkdir(parents=True)
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        (bundle / "_internal" / "python314.dll").write_bytes(b"MZ")
        owners = {builder._key(gone): distribution, builder._key(module): distribution}
        data = builder.bundle_record(bundle, record, owners=owners)
        assert data["files"] == {"Sashimono.exe": "build", "_internal/python314.dll": "python"}
        packages = data["packages"]
        assert isinstance(packages, dict)
        assert packages["sample"] == {"name": "sample", "version": "1.0"}
        path = builder.write_bundle_record(bundle, data)
        assert path.name == builder.BUNDLED_FILES_NAME
        # 置いた記録は zip に入れてよい物（組み立ての記録に無いと言って止めない）
        assert builder.untracked_files(bundle, record) == []


class TestTheUnpackedCopiesAreTheSame:
    def test_a_broken_copy_is_found(self, builder: ModuleType, tmp_path: Path) -> None:
        """展開した zip の写しが、組み立てたときの物と同じか

        名前だけを見ると、途中で消えた写しや壊れた写しでも通る
        """
        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        builder.assemble(bundle)
        expected = builder.notice_digests(bundle)
        assert "licenses/x264-b35605ac/COPYING" in expected
        assert "THIRD_PARTY_NOTICES.txt" in expected

        (bundle / "licenses" / "x264-b35605ac" / "COPYING").write_text("cut", encoding="utf-8")
        (bundle / "licenses" / "GPL-3.0.txt").unlink()
        changed = builder.changed_notices(bundle, expected)
        assert "中身が違う: licenses/x264-b35605ac/COPYING" in changed
        assert "無い: licenses/GPL-3.0.txt" in changed


class TestUnusedQtIsLeftOut:
    """PyInstaller がプラグインごと積む Qt の部品のうち、使わない物を外す

    外さないと zip が 18 MB ほど膨らみ、LGPL の部品として qtwebengine（580 MB）の
    ソースまで添付しなければならない
    """

    def test_the_listed_parts_are_removed(self, builder: ModuleType, tmp_path: Path) -> None:
        # 外し損ねると zip が 18 MB ほど膨らみ、LGPL の部品として qtwebengine のソースまで添付が要る
        # 使う Qt6Core まで外すと、配った exe が起動しない
        internal = tmp_path / "_internal"
        for relative in [*builder.UNUSED_QT_PARTS, "PySide6/Qt6Core.dll"]:
            (internal / relative).parent.mkdir(parents=True, exist_ok=True)
            (internal / relative).write_bytes(b"MZ")
        removed = builder.drop_unused_qt(tmp_path)
        assert set(removed) == set(builder.UNUSED_QT_PARTS)
        assert not (internal / "PySide6" / "Qt6Pdf.dll").exists()
        # 使う物には触らない
        assert (internal / "PySide6" / "Qt6Core.dll").exists()

    def test_a_part_still_in_use_stops_it(self, builder: ModuleType, tmp_path: Path) -> None:
        """外した DLL を残った物が読むなら止める 使った時点で落ちる zip になる"""
        internal = tmp_path / "_internal"
        (internal / "PySide6").mkdir(parents=True)
        (internal / "PySide6" / "QtQuick.pyd").write_bytes(b"MZ")
        (internal / "PySide6" / "Qt6Core.dll").write_bytes(b"MZ")
        imports = {"QtQuick.pyd": ["qt6quick.dll", "qt6core.dll"], "Qt6Core.dll": []}

        def reader(path: Path) -> list[str]:
            return imports[path.name]

        found = builder.dangling_imports(internal, builder.UNUSED_QT_PARTS, reader=reader)
        assert found == [("PySide6/QtQuick.pyd", "qt6quick.dll")]

    def test_nothing_dangles_when_nothing_uses_them(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        # 外した DLL を読まない物まで挙げると、組み立てが毎回「[NG] 外した … を … が読む」で止まる
        internal = tmp_path / "_internal"
        (internal / "PySide6").mkdir(parents=True)
        (internal / "PySide6" / "Qt6Widgets.dll").write_bytes(b"MZ")
        found = builder.dangling_imports(
            internal, builder.UNUSED_QT_PARTS, reader=lambda path: ["qt6core.dll"]
        )
        assert found == []

    def test_the_kept_qt_is_not_on_the_list(self, builder: ModuleType) -> None:
        # 画面・描画・絵の読み込みに使う物を誤って外すと、起動も描画もできない
        names = {Path(relative).name for relative in builder.UNUSED_QT_PARTS}
        for kept in (
            "Qt6Core.dll",
            "Qt6Gui.dll",
            "Qt6Widgets.dll",
            "Qt6OpenGL.dll",
            "qwindows.dll",
        ):
            assert kept not in names


class TestTheEditorCheckLeavesNoTrace:
    """編集画面の組み立ては、本人の設定に触れない

    編集画面は閉じるときに画面の並びを保存する 見せていない窓を閉じて保存すると、
    本人が整えた並びが既定の並びで上書きされる
    """

    def test_the_layout_is_not_written(self) -> None:
        # 自己診断が編集画面を閉じるときに本人の置き場へ書くと、整えた画面の並びが
        # 既定の並びで上書きされる
        from sashimono.selfcheck import _editor
        from sashimono.ui.workspace import config_root

        layout = config_root() / "workspace.ini"
        before = layout.read_bytes() if layout.exists() else None
        _editor()
        after = layout.read_bytes() if layout.exists() else None
        assert after == before, "確かめただけで画面の並びを書き換えている"

    def test_the_folders_come_back(self) -> None:
        # 向け先を戻し忘れると、そのあとの項目（スクリプト置き場）が一時フォルダを見る
        import os

        from sashimono.selfcheck import USER_FOLDER_VARIABLES, _isolated_user_folders

        before = {name: os.environ.get(name) for name in USER_FOLDER_VARIABLES}
        with _isolated_user_folders():
            assert os.environ["APPDATA"] != before["APPDATA"]
        assert {name: os.environ.get(name) for name in USER_FOLDER_VARIABLES} == before


class TestTheExportCheckUsesTheCpu:
    def test_without_libx264_it_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """CPU の符号化器が無ければ落とす GPU の符号化器へ逃げない

        逃げると、GPU の符号化器がある開発機では通り、無い機械では書き出せない
        zip を「動いた」として配ることになる
        """
        from sashimono import selfcheck

        monkeypatch.setattr(
            "sashimono.engine.encode.available_video_codecs", lambda: ["h264_nvenc", "h264_qsv"]
        )
        with pytest.raises(RuntimeError, match="libx264"):
            selfcheck._export()


class TestWithoutAConsole:
    """窓だけの exe をパイプ無しで起動すると、標準出力が無い（``sys.stdout`` が None）

    ダブルクリックやコマンドでそのまま打つとこうなる 書いても誰にも届かず、
    自己診断を頼んだ人には何も起きないように見える
    """

    def _capture(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
        shown: list[tuple[str, bool]] = []

        def fake(text: str, title: str, *, warning: bool) -> None:
            shown.append((text, warning))

        monkeypatch.setattr("sashimono.selfcheck._native_message", fake)
        monkeypatch.setattr(sys, "stdout", None)
        return shown

    def test_the_result_is_shown_in_a_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 標準出力の無い起動（ダブルクリック）で窓を出さないと、自己診断を頼んだ人には
        # 何も起きないように見える
        shown = self._capture(monkeypatch)
        monkeypatch.setattr(
            "sashimono.selfcheck.run_self_check", lambda: [CheckResult("GL で描く", True, "描けた")]
        )
        assert main(["sashimono", SELF_CHECK_FLAG]) == 0
        assert shown and "GL で描く" in shown[0][0]
        assert shown[0][1] is False

    def test_a_failure_is_shown_as_a_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 落ちた項目があるときは目立つ形で出す 情報の窓だと読み流される
        shown = self._capture(monkeypatch)
        monkeypatch.setattr(
            "sashimono.selfcheck.run_self_check", lambda: [CheckResult("GL で描く", False, "x")]
        )
        assert main(["sashimono", SELF_CHECK_FLAG]) == 1
        assert shown and shown[0][1] is True

    def test_it_does_not_need_qt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Qt が落ちていても結果は見せる

        Qt の DLL を積み忘れたときこそ結果を見せたい Qt の窓で出そうとすると、
        まさにそのときに何も出ない
        """
        shown = self._capture(monkeypatch)
        monkeypatch.setitem(sys.modules, "PySide6.QtWidgets", None)
        monkeypatch.setattr(
            "sashimono.selfcheck.run_self_check", lambda: [CheckResult("Qt", False, "DLL が無い")]
        )
        assert main(["sashimono", SELF_CHECK_FLAG]) == 1
        assert shown and "DLL が無い" in shown[0][0]


class TestTheWindowOnEachSystem:
    """自己診断の窓をどの OS でも出す（#612）

    前は Windows でだけ窓を出し、ほかの OS では黙って何もしなかった 標準出力の無い起動では、
    自己診断の落ちに気づく手段が終了コードしか残らない
    """

    @staticmethod
    def _which(*present: str) -> Any:
        return lambda name: f"/usr/bin/{name}" if name in present else None

    def test_macos_uses_its_own_dialog_and_passes_the_text_as_an_argument(self) -> None:
        # 結果を AppleScript の文へ埋めると、引用符を含む例外の文で文が壊れて窓が出ない
        from sashimono.selfcheck import _dialog_command

        text = '[NG] Rust の部品: "壊れた" \\ 置き場'
        command = _dialog_command(
            text, "題", warning=True, platform="darwin", which=self._which("osascript")
        )
        assert command is not None
        assert command[0] == "/usr/bin/osascript"
        assert command[-2:] == [text, "題"]
        assert all(text not in part for part in command[:-2])
        assert any("icon caution" in part for part in command)

    def test_linux_prefers_zenity_then_kdialog(self) -> None:
        # 壊れると、道具の入った Linux でも窓が出ず、結果の文の < や & が飾りとして読まれる
        from sashimono.selfcheck import _dialog_command

        zenity = _dialog_command(
            "<b>", "題", warning=False, platform="linux", which=self._which("zenity", "kdialog")
        )
        assert zenity is not None and zenity[:3] == ["/usr/bin/zenity", "--info", "--no-markup"]
        kdialog = _dialog_command(
            "結果", "題", warning=True, platform="linux", which=self._which("kdialog")
        )
        assert kdialog == ["/usr/bin/kdialog", "--title", "題", "--sorry", "結果"]
        assert (
            _dialog_command("x", "題", warning=True, platform="linux", which=self._which()) is None
        )

    def test_without_a_tool_qt_shows_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """道具の無い Linux では Qt の窓へ落とす 黙って何もしないと落ちに気づけない"""
        from sashimono import selfcheck

        shown: list[str] = []
        monkeypatch.setenv("DISPLAY", ":0")

        def qt(text: str, title: str, *, warning: bool) -> bool:
            shown.append(text)
            return True

        monkeypatch.setattr(selfcheck, "_qt_message", qt)
        assert selfcheck._native_message(
            "結果", "題", warning=True, platform="linux", which=self._which()
        )
        assert shown == ["結果"]

    def test_a_tool_that_could_not_open_falls_back_to_qt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、道具が画面に繋げなかったときに窓が出ないまま終わる
        from sashimono import selfcheck

        shown: list[str] = []
        monkeypatch.setenv("DISPLAY", ":0")
        monkeypatch.setattr(selfcheck, "_run_dialog", lambda command: False)

        def qt(text: str, title: str, *, warning: bool) -> bool:
            shown.append(text)
            return True

        monkeypatch.setattr(selfcheck, "_qt_message", qt)
        assert selfcheck._native_message(
            "結果", "題", warning=True, platform="linux", which=self._which("zenity")
        )
        assert shown == ["結果"]

    @pytest.mark.parametrize(
        ("tool", "code", "shown"),
        [
            ("zenity", 0, True),
            ("zenity", 5, True),
            ("zenity", 1, False),
            ("kdialog", 1, True),
            ("kdialog", -6, False),
            ("osascript", 0, True),
            ("osascript", 1, False),
        ],
    )
    def test_closing_is_told_apart_from_failing_to_open(
        self, monkeypatch: pytest.MonkeyPatch, tool: str, code: int, shown: bool
    ) -> None:
        # 壊れると、zenity が画面に繋げず 1 で終わったのを「閉じた」と読み、Qt の窓へ落ちない
        import subprocess

        from sashimono import selfcheck

        seen: dict[str, Any] = {}

        def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            seen.update(kwargs)
            return subprocess.CompletedProcess(command, code)

        monkeypatch.setattr(subprocess, "run", run)
        assert selfcheck._run_dialog([f"/usr/bin/{tool}", "x"]) is shown
        if tool == "zenity":
            assert seen["env"]["ZENITY_CANCEL"] == seen["env"]["ZENITY_ESC"] == "5"

    def test_no_screen_means_no_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 画面の無い Linux で Qt のアプリケーションを作ると、Qt がプロセスごと止める
        from sashimono import selfcheck

        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setattr(selfcheck, "_qt_message", lambda *a, **k: pytest.fail("Qt を呼んだ"))
        assert not selfcheck._native_message(
            "結果", "題", warning=True, platform="linux", which=self._which("zenity")
        )

    def test_qt_is_not_started_just_to_show_the_window(self) -> None:
        """アプリケーションが無いときに Qt の窓を出さない 土台の部品が無いと強制終了になる"""
        code = (
            "import sashimono.selfcheck as check\n"
            "print(check._qt_message('結果', '題', warning=True))\n"
            "from PySide6.QtWidgets import QApplication\n"
            "print(QApplication.instance() is None)\n"
        )
        environment = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"}
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
            env=environment,
            timeout=120,
            check=False,
        )
        assert completed.stdout.split() == ["False", "True"], completed.stderr


class TestOnlyCheckedZipsRemain:
    """dist に zip がある＝確かめ済み

    確かめて落ちた zip を残すと、動かない物を完成品と取り違えて配る
    """

    def _bundle(self, tmp_path: Path) -> Path:
        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        return bundle

    def test_a_failed_check_takes_the_zip_away(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 確かめて落ちた zip が dist に残ると、動かない物を完成品と取り違えて配る
        monkeypatch.setattr(builder, "smoke_test", lambda archive, notices: 1)
        target = tmp_path / "out.zip"
        assert builder.package(self._bundle(tmp_path), target) == 1
        assert not target.exists(), "確かめて落ちた zip が残っている"

    def test_the_folder_stays_for_a_look(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 何が足りないかを調べるには、組み立てたフォルダの方が要る
        monkeypatch.setattr(builder, "smoke_test", lambda archive, notices: 1)
        bundle = self._bundle(tmp_path)
        builder.package(bundle, tmp_path / "out.zip")
        assert (bundle / "Sashimono.exe").exists()

    def test_a_passed_check_keeps_it(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 確かめて通った zip まで消すと、組み立てを待った後の dist に配る zip が残らない
        monkeypatch.setattr(builder, "smoke_test", lambda archive, notices: 0)
        target = tmp_path / "out.zip"
        assert builder.package(self._bundle(tmp_path), target) == 0
        assert target.exists()


class TestNothingUncheckedIsLeft:
    """どの段で落ちても、確かめていない zip を完成品の名前で残さない"""

    def test_a_crash_while_checking_takes_the_zip_away(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """展開できない・exe が返ってこない（時間切れ）でも同じ"""
        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")

        def crash(archive: Path, notices: object) -> int:
            raise TimeoutError("exe が返ってこない")

        monkeypatch.setattr(builder, "smoke_test", crash)
        target = tmp_path / "out.zip"
        with pytest.raises(TimeoutError):
            builder.package(bundle, target)
        assert not target.exists()

    def test_the_previous_zip_goes_before_building(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """組み立てる前に前の zip を消す

        組み立てで落ちると zip を作る所まで進まない そこで消していては、
        前の物が今回の完成品に見えて残る
        """
        from sashimono import __version__

        old = tmp_path / f"SashimonoEdit-{__version__}-windows-x64.zip"
        old.write_bytes(b"previous build")
        # 組み立て済みの exe が無い＝組み立てに失敗した状態
        assert builder.main(["--skip-build"], dist=tmp_path) == 1
        assert not old.exists(), "組み立てに失敗したのに前の zip が残っている"


class TestThePythonIsPatched:
    """配る物は下限（MINIMUM_PYTHON）より古い Python で組まない（#410）

    0.2.2 は脆弱性の修正（3.14.8）が出た後に 3.14.7 で組まれ、直っていない ssl や zipfile を
    配った 下限は組み立てる時だけ見る 開発機の Python が古くても試験は走る
    """

    def test_the_version_is_read_from_the_dll(self, builder: ModuleType) -> None:
        """DLL の版情報の 3 つ目の欄（micro * 1000 + 段階）から micro を出す

        読み違えると 3.14.7 を 3.14.7150 と見て、古い Python を通す
        """
        assert builder.dll_python_version(python_dll_bytes((3, 14, 7))) == (3, 14, 7)
        assert builder.dll_python_version(python_dll_bytes((3, 15, 12))) == (3, 15, 12)
        assert builder.dll_python_version(b"MZ" + bytes(256)) is None

    @pytest.mark.skipif(sys.platform != "win32", reason="Python の DLL は Windows だけ")
    def test_the_real_dll_of_this_python_is_read(self, builder: ModuleType) -> None:
        """本物の DLL で読む 偽物だけで確かめると、本物の並びと違っても気付けない"""
        version = sys.version_info
        dll = Path(sys.base_prefix) / f"python{version.major}{version.minor}.dll"
        if not dll.is_file():
            pytest.skip(f"{dll} が無い（python.org 以外の Python）")
        expected = (version.major, version.minor, version.micro)
        assert builder.dll_python_version(dll.read_bytes()) == expected

    def test_older_than_the_minimum_is_refused(self, builder: ModuleType) -> None:
        """下限のすぐ下の版は止める 文言に下限と直し方の手掛かりを出す"""
        minimum = builder.MINIMUM_PYTHON
        assert minimum == minimum_python()
        problem = builder.python_problem(just_below(minimum), "組み立てに使う Python")
        assert problem is not None
        assert builder.version_text(minimum) in problem and "MINIMUM_PYTHON" in problem

    def test_the_version_below_a_new_series_can_be_faked(self, builder: ModuleType) -> None:
        """下限を 3.15.0 のような系列の頭へ上げても、すぐ下の版の偽の DLL を作れて読める

        作れないと、下限を上げた日に古い版を断る試験が版を比べる前に落ち、何も確かめなくなる
        """
        for minimum in ((3, 15, 0), (3, 14, 9)):
            below = just_below(minimum)
            assert below < minimum
            assert builder.dll_python_version(python_dll_bytes(below)) == below
            assert builder.python_problem(below, "組み立てに使う Python", minimum) is not None

    def test_the_minimum_or_newer_passes(self, builder: ModuleType) -> None:
        """下限ちょうどと新しい版は通す 次の修正版や次の版で組めなくなると出せない"""
        major, minor, micro = builder.MINIMUM_PYTHON
        for found in ((major, minor, micro), (major, minor, micro + 1), (major, minor + 1, 0)):
            assert builder.python_problem(found, "組み立てに使う Python") is None, found

    def test_an_unreadable_version_is_refused(self, builder: ModuleType) -> None:
        """版が読めないときも止める 通すと DLL の名前や形が変わった日から黙って確かめなくなる"""
        assert builder.python_problem(None, "zip に入った Python") is not None

    def test_python3_dll_is_not_taken_for_the_python_in_the_bundle_or_zip(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """python3.dll（安定 ABI の取り次ぎ）を本体と取り違えると、版を誤って読む

        本体（python3XX.dll）を積み損ねた物を python3.dll の版で通したり、取り次ぎの版が本体と
        違えば、正しい配布物を古い Python として断ったりする フォルダと zip の両方で、本体が
        無ければ読めない（None）とし、あれば本体の版を読むことを見る
        """
        internal = tmp_path / "Sashimono" / "_internal"
        internal.mkdir(parents=True)
        (internal / "python3.dll").write_bytes(python_dll_bytes((3, 1, 0)))
        assert builder.bundled_python_version(internal) is None
        assert builder.zip_python_version(self._zipped(internal, tmp_path / "only.zip")) is None
        (internal / "python314.dll").write_bytes(python_dll_bytes((3, 14, 9)))
        assert builder.bundled_python_version(internal) == (3, 14, 9)
        assert builder.zip_python_version(self._zipped(internal, tmp_path / "both.zip")) == (
            3,
            14,
            9,
        )

    @staticmethod
    def _zipped(internal: Path, archive: Path) -> Path:
        with zipfile.ZipFile(archive, "w") as opened:
            for path in sorted(internal.iterdir()):
                opened.write(path, f"Sashimono/_internal/{path.name}")
        return archive

    def test_an_old_python_stops_before_building(
        self,
        builder: ModuleType,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """古い Python では PyInstaller を走らせる前に止める 組み立てに 10 分ほど掛かる"""

        def build_anyway(_work: Path) -> None:
            raise AssertionError("古い Python のまま組み立てに進んだ")

        monkeypatch.setattr(builder, "running_python", lambda: just_below(minimum_python()))
        monkeypatch.setattr(builder, "write_version_file", build_anyway)
        assert builder.main([], dist=tmp_path) == 1
        assert "組み立てに使う Python" in capsys.readouterr().out

    def test_an_old_bundle_is_not_zipped(
        self, builder: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--skip-build で前に古い Python で組んだ物を zip にしない 今の Python は見ない"""
        bundle = tmp_path / builder.APP_NAME
        (bundle / "_internal").mkdir(parents=True)
        for name in builder.EXECUTABLES:
            (bundle / name).write_bytes(b"MZ")
        (bundle / "_internal" / "python314.dll").write_bytes(
            python_dll_bytes(just_below(minimum_python()))
        )
        assert builder.main(["--skip-build"], dist=tmp_path) == 1
        assert "組み立てた物の Python" in capsys.readouterr().out
        assert list(tmp_path.glob("*.zip")) == []


class TestTheExportCheckCountsFrames:
    # 書き出しは中で GL のコンテキストを作る GPU の無い CI では、切れたかを
    # 見る前に GL で落ちて、確かめたいことを確かめられない
    @pytest.mark.usefixtures("gpu")
    def test_a_truncated_export_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """書き出しが黙って途中で切れたら落とす

        1 コマでも読めれば通す形だと、見本（2 コマ）が 1 コマに切れても気づけない
        """
        from dataclasses import replace

        import sashimono.engine.encode as encode
        from sashimono import selfcheck

        real = encode.export_project

        def truncated(project: Project, settings: encode.ExportSettings, **kwargs: object) -> Path:
            return real(project, replace(settings, frame_range=(0, 1)))

        monkeypatch.setattr(encode, "export_project", truncated)
        with pytest.raises(RuntimeError, match="1 コマ"):
            selfcheck._export()


class TestTheEntryDoesNotNeedQt:
    """配布版は同じ exe が 3 つの役をする（編集画面・自己診断・導入ボタンの pip）

    入口の一番上で Qt を読むと、Qt の部品が欠けた配布版では自己診断にたどり着く
    前に落ちる 欠けたことを知りたいまさにそのときに、結果の窓も出ない
    別のプロセスで確かめる（このプロセスはもう Qt を読んでいる）
    """

    def _run(self, code: str, *extra: str) -> subprocess.CompletedProcess[str]:
        environment = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"}
        return subprocess.run(
            [sys.executable, "-c", code, *extra],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
            env=environment,
            timeout=300,
            check=False,
        )

    def test_the_entry_does_not_load_qt(self) -> None:
        # pip を走らせるだけのために Qt 一式を読まない
        completed = self._run("import sys, sashimono.app; print('PySide6' in sys.modules)")
        assert completed.stdout.strip() == "False", completed.stderr

    def test_the_self_check_reports_a_missing_qt(self, tmp_path: Path) -> None:
        """Qt が読めなくても自己診断は最後まで走り、結果を窓へ渡して 1 を返す"""
        shown = tmp_path / "shown.txt"
        code = (
            "import sys\n"
            "sys.modules['PySide6'] = None  # Qt の部品が欠けた配布版の代わり\n"
            "import sashimono.selfcheck as check\n"
            "def show(text, title, *, warning):\n"
            "    open(sys.argv[1], 'w', encoding='utf-8').write(text)\n"
            "check._native_message = show\n"
            "sys.stdout = None  # パイプ無しで起動した窓だけの exe の代わり\n"
            "from sashimono.app import main\n"
            "raise SystemExit(main(['sashimono', '--self-check']))\n"
        )
        completed = self._run(code, str(shown))
        assert completed.returncode == 1, completed.stderr
        assert shown.exists(), "結果の窓が出ていない"
        assert "[NG] Qt" in shown.read_text(encoding="utf-8")

    def test_the_self_check_reports_a_missing_rust_extension(self, tmp_path: Path) -> None:
        """Rust の部品（#607）が読めなくても、結果を窓へ渡して 1 を返す（#612）

        窓を Rust の側で出す作りにすると、拡張を積み忘れたときにまさに窓が出ない
        """
        shown = tmp_path / "shown.txt"
        # 全項目を走らせると GL と書き出しまで待つ Rust の部品の項目だけを本物のまま通す
        code = (
            "import sys\n"
            "sys.modules['sashimono.native._ext'] = None  # 拡張を積み忘れた配布版の代わり\n"
            "import sashimono.selfcheck as check\n"
            "def show(text, title, *, warning):\n"
            "    open(sys.argv[1], 'w', encoding='utf-8').write(text)\n"
            "check._native_message = show\n"
            "def only_native():\n"
            "    try:\n"
            "        return [check.CheckResult(check.NATIVE_CHECK_NAME, True, check._native())]\n"
            "    except Exception as exc:\n"
            "        return [check.CheckResult(check.NATIVE_CHECK_NAME, False, repr(exc))]\n"
            "check.run_self_check = only_native\n"
            "sys.stdout = None  # パイプ無しで起動した窓だけの exe の代わり\n"
            "raise SystemExit(check.main())\n"
        )
        completed = self._run(code, str(shown))
        assert completed.returncode == 1, completed.stderr
        assert shown.exists(), "結果の窓が出ていない"
        text = shown.read_text(encoding="utf-8")
        assert "[NG] Rust の部品" in text and "ExtensionMissingError" in text


def test_the_bundled_pictures_are_collected(builder: ModuleType) -> None:
    """同梱の絵（アイコン・磁石の印）を積む引数が組み立てに入っている

    抜けると、配る版でボタンの印が黙って消える 揃っているかは自己診断（同梱の絵）も見る
    """
    arguments = builder.pyinstaller_arguments(Path("work"), Path("dist"))
    index = arguments.index("--collect-data")
    assert arguments[index + 1] == "sashimono.resources"


def test_the_bundled_language_tables_are_collected(builder: ModuleType) -> None:
    """本体の言語の表（#577）を積む引数が組み立てに入っている

    抜けると、配る版で英語を選んでも日本語のまま出る 積んだかは自己診断（言語の表）も見る
    """
    arguments = builder.pyinstaller_arguments(Path("work"), Path("dist"))
    collected = [
        arguments[index + 1]
        for index, argument in enumerate(arguments)
        if argument == "--collect-data"
    ]
    assert "sashimono.locales" in collected


class TestTheExeCarriesItsVersion:
    """exe のプロパティ（版情報）に製品名と版が入る

    コード署名（SignPath Issue #255）の条件で、署名する exe の製品名と版をそろえる
    抜けると exe のプロパティが空のまま配られ、署名した後の表示と食い違う
    """

    @staticmethod
    def _strings(builder: ModuleType, version: str, tmp_path: Path) -> tuple[Any, dict[str, str]]:
        # PyInstaller が組み立てで読むのと同じ読み方で読む 書き方を誤れば組み立てで初めて落ちる
        versioninfo = pytest.importorskip("PyInstaller.utils.win32.versioninfo")
        path = tmp_path / "version_info.txt"
        path.write_text(
            builder.version_info_text(version, (ROOT / "LICENSE").read_text(encoding="utf-8")),
            encoding="utf-8",
        )
        info = versioninfo.load_version_info_from_text_file(str(path))
        table = info.kids[0].kids[0]
        return info, {entry.name: entry.val for entry in table.kids}

    def test_the_version_comes_from_the_single_source(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """版は ``__version__`` と同じ形（タグから ``v`` を除いた物） 製品名は固定"""
        from sashimono import __version__

        info, strings = self._strings(builder, __version__, tmp_path)
        assert strings["ProductVersion"] == __version__
        assert strings["FileVersion"] == __version__
        assert strings["ProductName"] == "Sashimono Edit"
        assert strings["OriginalFilename"] == "Sashimono.exe"
        assert strings["InternalName"] == "Sashimono"
        assert strings["FileDescription"]
        numbers = builder.version_numbers(__version__)
        assert info.ffi.fileVersionMS == (numbers[0] << 16) | numbers[1]
        assert info.ffi.productVersionLS == (numbers[2] << 16) | numbers[3]

    def test_the_owner_follows_the_license(self, builder: ModuleType, tmp_path: Path) -> None:
        """著作権の表記と会社名は LICENSE の持ち主 個人名を書かず、二か所に書き写さない"""
        _, strings = self._strings(builder, "1.0.0", tmp_path)
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        assert strings["LegalCopyright"] in license_text.splitlines()
        assert strings["LegalCopyright"].endswith(strings["CompanyName"])

    def test_a_beta_keeps_its_mark_in_the_text(self, builder: ModuleType, tmp_path: Path) -> None:
        """試験版は文字の欄にタグと同じ形を残し、固定の欄はプレリリースの印を立てる"""
        info, strings = self._strings(builder, "0.2.0b1", tmp_path)
        assert strings["ProductVersion"] == "0.2.0b1"
        assert builder.version_numbers("0.2.0b1") == (0, 2, 0, 0)
        assert info.ffi.fileFlags & 0x2

    def test_a_version_too_long_for_the_fields_is_refused(self, builder: ModuleType) -> None:
        """固定の欄は 4 つの 16 ビット 入らない版を黙って切り詰めない"""
        with pytest.raises(ValueError):
            builder.version_numbers("1.2.3.4.5")
        with pytest.raises(ValueError):
            builder.version_numbers("70000.0")

    def test_the_build_asks_for_the_version_file(self, builder: ModuleType) -> None:
        # main が書いた版情報を PyInstaller へ渡さないと、exe のプロパティが空のまま配られ、
        # 署名した後の発行元の表示と製品名・版が食い違う
        arguments = builder.pyinstaller_arguments(Path("work"), Path("dist"))
        index = arguments.index("--version-file")
        assert Path(arguments[index + 1]) == Path("work") / builder.VERSION_FILE_NAME

    def test_the_clean_machine_checks_the_same_name(self, builder: ModuleType) -> None:
        """CI のまっさらな機械は、配る zip の exe の版情報を同じ製品名で照らす"""
        script = (ROOT / "tools" / "check_clean_machine.ps1").read_text(encoding="utf-8-sig")
        assert f"$ExpectedProduct = '{builder.PRODUCT_NAME}'" in script
        assert "(Get-Item -LiteralPath $Exe).VersionInfo" in script


def _values(arguments: list[str], flag: str) -> set[str]:
    return {arguments[i + 1] for i, value in enumerate(arguments) if value == flag}


class TestTheStandardLibraryGoesIn:
    """後から入れる部品（AI 連携・字幕起こし）が使う標準ライブラリを配布版に積む

    PyInstaller は本体が import する物しか積まない AI 連携を入れて送った途端に
    ``No module named 'zoneinfo'`` で止まった（pydantic が読む 利用者の画面）
    """

    def test_the_whole_library_is_asked_for(self, builder: ModuleType) -> None:
        # 後から入れる部品が使う標準ライブラリを積み忘れると、配布版で AI 連携を入れて送った途端に
        # No module named 'zoneinfo' のように止まる
        arguments = builder.pyinstaller_arguments(Path("w"), Path("d"))
        asked = _values(arguments, "--hidden-import") | _values(arguments, "--collect-submodules")
        assert {"zoneinfo", "email", "xml", "json", "asyncio", "sqlite3", "tomllib"} <= asked
        # 包みは下の部品まで（email.mime.text など）
        assert {"email", "xml", "concurrent"} <= _values(arguments, "--collect-submodules")
        # 画面の部品（Tk）と Python 自身の試験は積まない
        assert not {"tkinter", "test", "idlelib"} & asked

    def _record(self, tmp_path: Path, pyz: list[str]) -> Path:
        (tmp_path / "COLLECT-00.toc").write_text(
            repr(([("select.pyd", r"C:\py\select.pyd", "EXTENSION")],)), encoding="utf-8"
        )
        entries = [(name, rf"C:\py\{name}.py", "PYMODULE") for name in pyz]
        (tmp_path / "PYZ-00.toc").write_text(repr((r"C:\PYZ", entries)), encoding="utf-8")
        with zipfile.ZipFile(tmp_path / "base_library.zip", "w") as base:
            base.writestr("os.pyc", b"")
        return tmp_path

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="積む標準ライブラリは組み立てる機械の物で決まり、配る zip は Windows でしか組まない"
        "（ほかの OS では fcntl が読めて数に入る）",
    )
    def test_a_missing_one_stops_the_build(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 前の組み立ては zoneinfo を持たず、AI 連携が送った途端に落ちた
        monkeypatch.setattr(builder, "runtime_distributions", lambda: ["x"])
        monkeypatch.setattr(
            builder, "imported_stdlib", lambda d: {"zoneinfo", "json", "os", "select", "fcntl"}
        )
        record = self._record(tmp_path, ["json"])
        # fcntl は Windows に無いので数えない（積めず、Windows では読まれない）
        assert builder.missing_stdlib(record) == ["zoneinfo"]
        assert builder.missing_stdlib(self._record(tmp_path, ["json", "zoneinfo"])) == []

    def test_the_imports_are_read_from_the_real_sdk(self, builder: ModuleType) -> None:
        # この機械に入っている AI 連携の部品から、使う標準ライブラリを字面で集められる
        found = builder.runtime_distributions()
        if not found:
            pytest.skip("AI 連携の部品がこの機械に入っていない")
        needed = builder.imported_stdlib(found)
        assert "zoneinfo" in needed and "asyncio" in needed


class TestTheImportCheck:
    """配布版の exe の中で部品を import してみる口（組み立ての道具が使う）"""

    def test_the_path_files_of_the_runtime_are_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # pywin32 は .pth で win32/lib を探す道へ足す 入れた置き場の .pth を読まないと、
        # 配布版では pywintypes が無いと言って AI 連携が動かなかった（組み立ての確かめで分かった）
        from sashimono.runtime import read_path_files

        inner = tmp_path / "win32" / "lib"
        inner.mkdir(parents=True)
        (inner / "sashimono_pth_probe.py").write_text("VALUE = 1\n", encoding="utf-8")
        (tmp_path / "probe.pth").write_text("win32/lib\n", encoding="utf-8")
        monkeypatch.setattr(sys, "path", list(sys.path))
        read_path_files(str(tmp_path))
        assert str(inner) in sys.path

    def test_the_pywin32_dlls_are_on_the_path_in_the_package(
        self, frozen: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布版では入れた置き場の ``pywin32_system32`` を探す道へ足す

        固めた exe の中の pywintypes は ``pywintypes314.dll`` を探す道の上でしか探さない
        .pth はそこを DLL の置き場にするだけなので、0.1.0 の zip は AI 連携を入れても
        ``Module 'pywintypes' isn't in frozen sys.path`` で読めなかった（展開した zip で確かめた）
        """
        from sashimono.runtime import read_path_files

        place = tmp_path / "runtime"
        dlls = place / "pywin32_system32"
        dlls.mkdir(parents=True)
        (dlls / "pywintypes314.dll").write_bytes(b"")
        monkeypatch.setattr(sys, "path", list(sys.path))
        read_path_files(str(place))
        assert str(dlls) in sys.path

    def test_a_readable_module_passes(self, tmp_path: Path) -> None:
        # 読める部品で 1 を返すと、開発の環境の --add-on-check が入った部品まで
        # 読めないと言って落ちる
        (tmp_path / "sashimono_import_probe.py").write_text("VALUE = 1\n", encoding="utf-8")
        assert main(["sashimono", "--import-check", str(tmp_path), "sashimono_import_probe"]) == 0

    def test_a_missing_module_fails_and_says_which(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 読めない部品で 0 を返すと、AI 連携を読めない置き場でも --add-on-check が通る
        # 名前を出さないと、どの部品が欠けたかを確かめの要約から辿れない
        (tmp_path / "sashimono_import_broken.py").write_text(
            "import no_such_stdlib_part\n", encoding="utf-8"
        )
        assert main(["sashimono", "--import-check", str(tmp_path), "sashimono_import_broken"]) == 1
        assert "no_such_stdlib_part" in capsys.readouterr().out


class TestTheAddOnsAreCheckedTheUsersWay:
    """配る zip の確かめは、後から入れる部品を使う人と同じ道で入れて読む（``--add-on-check``）

    前は開発の .venv の置き場を足して読んだ pip の ``--target`` とは並びが違い、0.1.0 では
    手元の zip で通って、配った zip では AI 連携が読めなかった CI の確かめる機械には
    Python が無いので、入れ方と読み方は exe 自身が持つ
    """

    def _calls(
        self, monkeypatch: pytest.MonkeyPatch, *extra: str, pip_code: int = 0
    ) -> tuple[list[list[str]], int, list[float]]:
        """開発の環境の道（子で走らせる）の呼び出しを集める"""
        from sashimono import addon_check

        calls: list[list[str]] = []
        waits: list[float] = []

        def fake_call(arguments: list[str], lines: list[str], timeout: float) -> int:
            calls.append(list(arguments))
            waits.append(timeout)
            return pip_code if arguments[1:3] == ["-m", "pip"] else 0

        monkeypatch.setattr(addon_check, "_call", fake_call)
        code = main(["sashimono", "--add-on-check", "add-ons", *extra])
        return calls, code, waits

    def _frozen_calls(
        self, monkeypatch: pytest.MonkeyPatch, *extra: str, pip_code: int = 0
    ) -> tuple[list[list[str]], list[tuple[str, list[str]]], int]:
        """配布版の道の pip と読む所の呼び出しを集める 子を起こしたら落とす"""
        from sashimono import addon_check

        pips: list[list[str]] = []
        reads: list[tuple[str, list[str]]] = []

        def fake_pip(arguments: list[str], **_: object) -> int:
            pips.append(list(arguments))
            return pip_code

        def fake_read(places: str, modules: list[str], write: object = None) -> int:
            reads.append((places, list(modules)))
            return 0

        _refuse_children(monkeypatch)
        monkeypatch.setattr(addon_check, "run_pip_in_worker", fake_pip)
        monkeypatch.setattr(addon_check, "import_check", fake_read)
        code = main(["sashimono", "--add-on-check", "add-ons", *extra])
        return pips, reads, code

    def test_the_caller_sets_how_long_each_child_may_take(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CI は段を待つ秒数を渡す 渡さないと 30 分ずつ待ち、ジョブの制限を超えて要約が残らない"""
        from sashimono.addon_check import ADD_ON_PACKS, INSTALL_TIMEOUT

        _, code, waits = self._calls(monkeypatch, "300")
        assert code == 0
        assert waits == [300.0] * (len(ADD_ON_PACKS) + 1)
        _, _, defaults = self._calls(monkeypatch)
        assert set(defaults) == {INSTALL_TIMEOUT}

    @pytest.mark.parametrize("seconds", ["abc", "0", "-5", "nan", "inf"])
    def test_an_unreadable_wait_is_refused(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch, seconds: str
    ) -> None:
        """読めない秒数を既定に置き換えて走らせない 何も入れずに 2 で終わる"""
        pips, reads, code = self._frozen_calls(monkeypatch, seconds)
        assert code == 2
        assert pips == []
        assert reads == []

    def test_a_child_that_takes_too_long_is_written_down(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """時間切れは [NG] の行を残して 1 で終わる 呼んだ側はその行を要約に書ける"""
        from sashimono import addon_check

        def too_long(*_: object, **__: object) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired("pip", 1)

        monkeypatch.setattr(subprocess, "run", too_long)
        lines: list[str] = []
        assert addon_check._call(["python", "-m", "pip"], lines, 7) == 1
        assert lines[0].startswith("[NG] 7 秒で終わらない")

    def test_a_pip_in_the_app_that_takes_too_long_is_stopped_and_written_down(
        self, frozen: Path, stuck_pip: StuckPip, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布版の pip は同じプロセスで走る 同期の読み書きの中で戻らなくても、期限で [NG] を
        書いて返す

        pip が戻るまで期限を見ないと、[NG] を書く前に外の待ちの制限で exe ごと止められ、
        CI と組み立ての道具がどの段で止まったかを読めない（PR #254 のレビュー）
        """
        from sashimono import addon_check

        monkeypatch.setattr(runtime_module, "_CANCEL_GRACE_SECONDS", 0.3)
        lines: list[str] = []
        codes: list[int] = []
        caller = threading.Thread(
            target=lambda: codes.append(addon_check._install_here(["install", "x"], lines, 0.2)),
            daemon=True,
        )
        caller.start()
        caller.join(timeout=10.0)
        assert not caller.is_alive(), "戻らない pip を期限で切らずに待ち続けた"
        assert codes == [1]
        assert lines[-1].startswith("[NG] 0.2 秒で終わらない")

    def test_the_exe_pip_installs_what_the_buttons_install(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 導入ボタンと違う引数で入れて確かめると、ボタンでは入らない zip が確かめを通って配られる
        from sashimono.ai.environment import AI_PACK
        from sashimono.asr.environment import ASR_PACK
        from sashimono.asr.speakers import SPEAKER_PACK
        from sashimono.engine.vision.parts import RAPIDOCR_PACK, VISION_PACK
        from sashimono.runtime import install_arguments

        pips, _, code = self._frozen_calls(monkeypatch)
        target = Path("add-ons")
        assert code == 0
        # 導入ボタンと同じ引数（wheel だけ・--target） 字幕起こしは CUDA ランタイムを除く
        assert pips[0] == install_arguments(AI_PACK, target, extra=False)
        assert pips[1] == install_arguments(ASR_PACK, target, extra=False)
        # 話者の分離（#323）も同じ 入れずに配ると、sherpa_onnx が配布版で読めないまま、
        # 分けようとした人の手元で初めて落ちる
        assert pips[2] == install_arguments(SPEAKER_PACK, target, extra=False)
        # 画面の解析（#324）も設定の窓の導入と同じ引数 入れずに配ると、winrt の包みや
        # onnxruntime が配布版で読めないまま、使う人の手元で初めて落ちる
        assert pips[3] == install_arguments(VISION_PACK, target, extra=False)
        # 飾った文字の読み取り（RapidOCR 2026-10-21）も同じ 入れずに配ると、OpenCV が配布版で
        # 読めないまま、選んだ人の手元で初めて落ちる
        assert pips[4] == install_arguments(RAPIDOCR_PACK, target, extra=False)
        assert "--only-binary" in pips[0]
        assert not set(ASR_PACK.extra) & set(pips[1])

    def test_the_exe_checks_without_starting_itself_again(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布版の確かめは、exe が自分自身を子として起こさない

        自分を ``-m pip`` で起こして PyPI から落とした物を書き込み、さらに別の exe で読む流れの
        途中で、利用者の機械の Windows Defender が 0.1.3 の exe を Bearfoos.A!ml と見て消した
        子を起こすと _refuse_children が落とす
        """
        from sashimono.addon_check import ADD_ON_MODULES

        pips, reads, code = self._frozen_calls(monkeypatch)
        assert code == 0
        # AI 連携・字幕起こし・話者の分離（#323）・画面の解析・飾った文字の読み取り（#324）
        assert len(pips) == 5
        # 入れた導入先だけを、起動のときと同じ読み方でこのプロセスの中で読む
        assert reads == [("add-ons", list(ADD_ON_MODULES))]
        assert {"claude_agent_sdk", "faster_whisper", "onnxruntime", "rapidocr", "sherpa_onnx"} <= (
            set(ADD_ON_MODULES)
        )
        # 字幕起こしの onnxruntime を話者の分離の sherpa_onnx より先に読む（#323）
        assert ADD_ON_MODULES.index("onnxruntime") < ADD_ON_MODULES.index("sherpa_onnx")
        # onnxruntime は winrt の包みより先に読む 逆の順ではプロセスごと落ちる（#324）
        winrt = [name for name in ADD_ON_MODULES if name.startswith("winrt")]
        assert winrt
        assert ADD_ON_MODULES.index("onnxruntime") < ADD_ON_MODULES.index(winrt[0])
        assert ADD_ON_MODULES.index("onnxruntime") < ADD_ON_MODULES.index("rapidocr")

    def test_the_read_lines_reach_the_summary(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """同じプロセスで読んだ結果の行も、確かめの要約へ出る 出ないと CI が何で落ちたか読めない"""
        from sashimono import addon_check

        _refuse_children(monkeypatch)
        monkeypatch.setattr(sys, "path", list(sys.path))
        monkeypatch.setattr(addon_check, "run_pip_in_worker", lambda arguments, **_: 0)
        monkeypatch.setattr(addon_check, "ADD_ON_MODULES", ("sashimono_no_such_add_on",))
        assert main(["sashimono", "--add-on-check", "add-ons"]) == 1
        assert "[NG] sashimono_no_such_add_on" in capsys.readouterr().out

    def test_development_still_uses_python_children(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """開発の環境は本物の Python があるので、今までどおり子で入れて、別のプロセスで読む"""
        from sashimono.addon_check import ADD_ON_MODULES

        calls, code, _ = self._calls(monkeypatch)
        assert code == 0
        assert calls[0][:3] == [sys.executable, "-m", "pip"]
        assert calls[-1] == [
            sys.executable,
            "-m",
            "sashimono",
            "--import-check",
            "add-ons",
            *ADD_ON_MODULES,
        ]

    def test_a_failed_install_is_a_failure(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """入らなければ落とす 確かめずに通すと、導入ボタンが止まる zip を配ることになる"""
        pips, reads, code = self._frozen_calls(monkeypatch, pip_code=1)
        assert code == 1
        assert len(pips) == 1
        assert reads == []

    def test_the_build_tool_asks_the_exe(
        self, builder: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """組み立ての道具は入れ方を書き写さず、exe の ``--add-on-check`` に任せる"""
        calls: list[list[str]] = []

        def fake_run(
            executable: Path, arguments: list[str], folder: str, **_: object
        ) -> subprocess.CompletedProcess[str]:
            calls.append(list(arguments))
            return subprocess.CompletedProcess(arguments, 1, "[NG] x", "")

        monkeypatch.setattr(builder, "_run", fake_run)
        failures = builder.runtime_import_failures(Path("Sashimono.exe"), "folder")
        assert calls == [["--add-on-check", str(Path("folder") / "add-ons")]]
        assert len(failures) == 1

    def test_the_clean_machine_check_asks_the_exe_after_the_firewall(self) -> None:
        """CI のまっさらな機械でも同じ口で確かめる 外へ出ないことを数え終え、止めた規則を
        戻した後で走らせる 前で走らせると、自己診断が外へ出たように数えられるか、pip が
        止められて落ちる
        """
        text = (ROOT / "tools" / "check_clean_machine.ps1").read_text(encoding="utf-8-sig")
        # 最後に出てくる Restore-NetworkGuard が、確かめ全体の finally で戻す所
        restored = text.rindex("Restore-NetworkGuard")
        asked = text.index("'--add-on-check'")
        assert restored < asked

    def test_the_clean_machine_waits_fit_in_the_job(self) -> None:
        """clean-machine の待ちの上限を足した物が、ジョブの制限（timeout-minutes）より短い

        長いと、時間切れの段が要約を書く前に Actions がジョブを取り消し、どこで止まったかが
        残らない（PR #243 のレビュー） 待ちを 1 つ延ばすか、ジョブの制限を縮めると落ちる
        """
        from sashimono.addon_check import ADD_ON_PACKS

        script = (ROOT / "tools" / "check_clean_machine.ps1").read_text(encoding="utf-8-sig")
        workflow = (ROOT / ".github" / "workflows" / "package.yml").read_text(encoding="utf-8")
        job = workflow[workflow.index("  clean-machine:") :]
        limit = int(re.search(r"timeout-minutes: (\d+)", job)[1]) * 60  # type: ignore[index]

        def number(pattern: str) -> int:
            found = re.search(pattern, script)
            assert found is not None, pattern
            return int(found[1])

        step = number(r"\$AddOnStepSeconds = (\d+)")
        # exe は子（機能ごとの pip と読む exe）を 1 つずつ step 秒まで待つ
        # CI はその全部と起動の分を待つ
        assert f"$AddOnSeconds = $AddOnStepSeconds * {len(ADD_ON_PACKS) + 1} + 60" in script
        variables = {"$AddOnSeconds": step * (len(ADD_ON_PACKS) + 1) + 60}

        default_exe = number(r"function Invoke-Exe\(.*\[int\]\$TimeoutSeconds = (\d+)\)")
        exe_calls = re.findall(r"= Invoke-Exe '[^']+' @\(.*\)(?: (\S+))?\r?$", script, re.M)
        assert len(exe_calls) == 3, exe_calls
        exe_waits = [
            default_exe if not wait else variables[wait] if wait in variables else int(wait)
            for wait in exe_calls
        ]
        # 端末用の exe（#505）は 1 回ずつ既定の秒まで待つ 呼ぶ所は 1 か所で、段の数だけ回る
        default_cli = number(r"function Invoke-Cli\(.*\[int\]\$TimeoutSeconds = (\d+)\)")
        assert (
            len(re.findall(r"= Invoke-Cli \$step\.Name \$step\.Arguments\r?$", script, re.M)) == 1
        )
        cli_steps = len(re.findall(r"@\{ Name = 'cli-", script))
        assert cli_steps == 3, cli_steps
        exe_waits += [default_cli] * cli_steps

        probe = number(r"function Measure-PowerShell\(.*\[int\]\$TimeoutSeconds = (\d+)\)")
        probes = len(re.findall(r"^\s*Measure-PowerShell '", script, re.M))
        # 窓が出るまで・出してから待つ・閉じるのを待つ
        window = (
            number(r"\$deadline = \(Get-Date\)\.AddSeconds\((\d+)\)")
            + number(r"\[int\]\$WindowSeconds = (\d+)")
            + number(r"\$window\.WaitForExit\((\d+)\)") // 1000
        )
        # 自動更新の入れ替え（#279） 起こした版が終わるまでと、入れ替え係が終わるまで
        swap = number(r"function Test-Swap\(.*\[int\]\$TimeoutSeconds = (\d+)\)") + (
            number(r"\$first\.WaitForExit\((\d+)\)") // 1000
        )
        swaps = len(re.findall(r"= Test-Swap '", script))
        assert swaps == 2, swaps
        # 数えない段（取り出し・展開・ファイアウォールの見本・記録を待つ 5 秒・公開版を落とす・
        # 入れ替えの展開・要約）の分
        rest = 420
        total = sum(exe_waits) + probe * probes + window + swap * swaps + rest
        assert total < limit, (exe_waits, probe * probes, window, swap * swaps, rest, limit)


class TestTheProjectArgumentBeforeLeavingTheFolder:
    """起動の頭で作業場所をインストール先の外へ移す前に、開くプロジェクトを絶対の場所にする（#279）

    相対のまま移すと、``Sashimono.exe 作品.sme`` と渡した物を移した先で探して開けず、
    保存も別の場所へ書く
    """

    def test_a_relative_project_becomes_absolute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 相対のまま作業場所を移すと、Sashimono.exe 作品.sme と渡した作品を移した先で探して開けず、
        # 更新で起こし直すときにも別の場所を渡す
        from sashimono.app import absolute_project_argument

        monkeypatch.chdir(tmp_path)
        assert absolute_project_argument(["Sashimono.exe", "作品.sme", "-x"]) == [
            "Sashimono.exe",
            str((tmp_path / "作品.sme").resolve()),
            "-x",
        ]

    @pytest.mark.parametrize("arguments", [["Sashimono.exe"], ["Sashimono.exe", "-platform"]])
    def test_other_arguments_are_left_alone(self, arguments: list[str]) -> None:
        # Qt の -platform などを場所に書き換えると Qt の指定として効かず、引数の無い起動で
        # 1 つ目を読もうとして落ちると、いつもの起動が編集画面まで届かない
        from sashimono.app import absolute_project_argument

        assert absolute_project_argument(arguments) == arguments


class TestAScriptIsNotTakenForAProject:
    """配布版の exe に Python の台本を渡されても、編集画面を立てずに失敗で終わる

    pip はソースの形（sdist）から組むとき ``sys.executable`` に ``__pip-runner__.py`` を渡す
    0.1.0 の exe はそれをプロジェクトとして開こうとして編集画面を裏で立て、導入が終わらなかった
    """

    def test_the_pip_runner_is_refused(
        self, frozen: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 台本を渡された exe が編集画面を立てると、pip がソースの形から組む導入が終わらない
        # 台本の名前を出さないと、なぜ失敗したかを pip の出力から読めない
        import sashimono.app as app

        def no_editor(arguments: list[str]) -> int:
            raise AssertionError("編集画面を立てた")

        monkeypatch.setattr(app, "_start_editor", no_editor)
        runner = r"C:\Sashimono\_internal\pip\__pip-runner__.py"
        assert app.main([str(frozen), runner, "install", "hatchling"]) == 1
        assert "__pip-runner__.py" in capsys.readouterr().err

    def test_a_project_still_opens(self, frozen: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """プロジェクトの場所（``作品.sme``）は今までどおり編集画面へ渡す"""
        import sashimono.app as app

        opened: list[list[str]] = []

        def editor(arguments: list[str]) -> int:
            opened.append(arguments)
            return 0

        monkeypatch.setattr(app, "_start_editor", editor)
        assert app.main([str(frozen), "作品.sme"]) == 0
        assert opened == [[str(frozen), "作品.sme"]]


class TestTheAssistantSaysWhatIsMissing:
    """AI アシスタントの窓に ModuleNotFoundError のまま出さない（利用者の画面）"""

    def test_a_missing_standard_part_points_to_an_update(self) -> None:
        # 標準ライブラリの欠けを入れ直しへ案内すると、配布版の不具合なので何度入れ直しても直らない
        # ModuleNotFoundError のまま出すと、アシスタントの窓を見た人は何をすればよいか分からない
        from sashimono.ai.session import _explain

        text = _explain(ModuleNotFoundError("No module named 'zoneinfo'", name="zoneinfo"))
        assert "zoneinfo" in text and "標準" in text and "更新" in text
        assert "ModuleNotFoundError" not in text

    def test_a_missing_add_on_points_to_reinstalling(self) -> None:
        # 足りない部品の名前と「環境を更新」の案内が無いと、アシスタントが動かない人が
        # 入れ直しに辿り着けない
        from sashimono.ai.session import REINSTALL_HINT, _explain

        text = _explain(ModuleNotFoundError("No module named 'anyio'", name="anyio"))
        assert "anyio" in text and REINSTALL_HINT in text


class TestTheUpdateParts:
    """自動更新の部品が配布版の中で動くかを、zip からの確かめが見る（ネットワークへは出ない）"""

    def test_the_build_info_goes_into_the_zip(self, builder: ModuleType, tmp_path: Path) -> None:
        """書き付けが無いと、配った版がこの zip を新しい版として受け取れない"""
        from sashimono import __version__
        from sashimono.runtime import python_abi
        from sashimono.update.package import read_build_info

        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        builder.assemble(bundle)
        info = read_build_info(bundle)
        assert info is not None
        assert (info.version, info.python_abi) == (__version__, python_abi())
        # 使用許諾の照合には混ぜない（写しではない）
        assert builder.BUILD_INFO_NAME not in builder.notice_digests(bundle)

    def test_the_build_info_is_not_a_stray_file(self, builder: ModuleType, tmp_path: Path) -> None:
        # assemble が置く書き付けを記録に無いファイルと数えると、組み立てが毎回 [NG] で止まる
        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        (bundle / "Sashimono.exe").write_bytes(b"MZ")
        builder.assemble(bundle)
        record = tmp_path / "record"
        record.mkdir()
        entries = [("Sashimono.exe", r"C:\work\Sashimono.exe", "EXECUTABLE")]
        (record / "COLLECT-00.toc").write_text(repr((entries,)), encoding="utf-8")
        assert builder.untracked_files(bundle, record) == []

    def test_the_exe_name_matches(self, builder: ModuleType) -> None:
        """入れ替え係が起こす名前と、組み立てる名前が食い違うと、入れた版を起こせない"""
        from sashimono.update.package import APP_EXE

        assert f"{builder.APP_NAME}.exe" == APP_EXE

    def test_a_failing_update_item_fails_the_zip(self, builder: ModuleType, tmp_path: Path) -> None:
        """自己診断の「自動更新」が通らない zip・書き付けの無い zip は配らない"""
        home = tmp_path / "Sashimono"
        home.mkdir()
        builder.assemble(home)
        passed = f"[ok] {builder.UPDATE_CHECK_NAME}: 確かめた"
        assert builder.update_failures(home, passed) == []
        assert builder.update_failures(home, f"[NG] {builder.UPDATE_CHECK_NAME}: 落ちた")
        (home / builder.BUILD_INFO_NAME).unlink()
        assert builder.update_failures(home, passed)

    def test_the_zip_carries_its_own_swap_script(self, builder: ModuleType, tmp_path: Path) -> None:
        """入れ替え係の台本を zip に積み、書き付けに受け渡しの版と場所を書く（#279）

        積まないと、1 つ前の版は自分の台本で入れ替え、台本の直しが 1 つ前の版からの更新に
        効かない 古い版の台本の不具合（作業場所）で入れ替えが断られ続けたのが #279
        """
        from sashimono.update.package import Layout, read_build_info
        from sashimono.update.swap import HELPER_SCRIPT, SwapPlan, helper_script

        home = tmp_path / "Sashimono.new"
        home.mkdir()
        builder.assemble(home)
        (home / "Sashimono.exe").write_bytes(b"MZ")
        info = read_build_info(home)
        assert info is not None and info.swap_script == builder.BUNDLED_SCRIPT
        assert helper_script(SwapPlan("apply", Layout(tmp_path / "Sashimono"))) == (
            HELPER_SCRIPT,
            True,
        )
        passed = f"[ok] {builder.UPDATE_CHECK_NAME}: 確かめた"
        (home / builder.BUNDLED_SCRIPT).write_text("exit 1", encoding="utf-8")
        assert builder.update_failures(home, passed)
        (home / builder.BUNDLED_SCRIPT).unlink()
        assert builder.update_failures(home, passed)

    def test_the_self_check_rehearses_an_update(self) -> None:
        """使い捨ての鍵と見本のリリースで、署名・照合・展開・入れ替えまでを通す"""
        from sashimono.selfcheck import _update

        detail = _update()
        assert "署名・照合・展開" in detail
        assert "公開鍵" in detail
        if sys.platform == "win32":
            assert "入れ替え（PowerShell）" in detail

    @pytest.mark.skipif(sys.platform != "win32", reason="入れ替え係は Windows の PowerShell")
    def test_a_swap_that_does_not_start_says_why(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """入れ替え係が走らないとき、待ちきれなかったのか、すぐ終わったのかを添える

        理由の無い 1 行では、CI のまっさらな Windows で落ちたとき（PowerShell の初めての
        起動が 20 秒を超えた Issue #33）に、遅いのか走れないのかを分けられなかった
        """
        from sashimono.update import rehearsal
        from sashimono.update.swap import Launched

        def gave_up(launched: Launched) -> bool:
            # 本物の wait_started と同じく、見切った入れ替え係は止める 残すと試験の後に
            # 一時フォルダの中で入れ替えを続ける
            launched.process.kill()
            launched.process.wait()
            return False

        monkeypatch.setattr(rehearsal, "wait_started", gave_up)
        with pytest.raises(RuntimeError, match=r"走らない（\d+ 秒 終了コード"):
            rehearsal.rehearse(tmp_path)

    def test_the_exit_code_is_read_after_the_kill_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """見切った入れ替え係の終了コードは、終わるのを待ってから読む

        wait_started は kill するが待たない Windows の kill は終わらせる指示を出すだけで、
        すぐ読むと終了コードが None になり、走れなかったのか見切ったのかが分からない
        """
        from sashimono.update import rehearsal
        from sashimono.update.swap import Launched

        class SlowToDie:
            """kill の後、wait されるまで終わったことにならないプロセスの代わり"""

            returncode: int | None = None

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 1
                return 1

            def poll(self) -> int | None:
                return self.returncode

        def fake_launch(plan: object, folder: Path) -> Launched:
            return Launched(SlowToDie(), folder / "result.txt")  # type: ignore[arg-type]

        def gave_up(launched: Launched) -> bool:
            launched.process.kill()
            return False

        monkeypatch.setattr(rehearsal, "launch", fake_launch)
        monkeypatch.setattr(rehearsal, "wait_started", gave_up)
        with pytest.raises(RuntimeError, match="終了コード 1 ") as raised:
            rehearsal.rehearse(tmp_path, swap=True)
        assert "None" not in str(raised.value)


class TestTheSelfCheckOnAnEnglishWindows:
    """英語の Windows（CI の Windows も同じ）では、パイプの文字コードが cp1252 になる

    日本語を 1 文字も書けず、結果を出す前に落ちていた 終了コードだけが 1 になり、
    どの部品が動かないのかを知る手段が無くなる
    """

    def test_a_narrow_pipe_is_switched_to_utf8(self) -> None:
        # cp1252 のまま書くと英語の Windows（CI）で結果を出す前に落ち、終了コードの 1 だけが残る
        from sashimono.selfcheck import _make_writable

        stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        text = "[ok] 版: 0.1.0（配布版）"
        _make_writable(stream, text)
        stream.write(text)
        stream.flush()
        assert stream.encoding == "utf-8"

    def test_a_japanese_windows_keeps_its_own(self) -> None:
        """書ける出口は変えない 変えると ``| more`` で読む人の画面が化ける"""
        from sashimono.selfcheck import _make_writable

        stream = io.TextIOWrapper(io.BytesIO(), encoding="cp932")
        _make_writable(stream, "[ok] 版: 0.1.0（配布版）")
        assert stream.encoding == "cp932"


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Visual C++ の実行時の部品は Windows の配布版だけの話 場所も Windows の書き方（\\"
    " の区切り）",
)
class TestTheVcRuntimeCheck:
    """配布版が Visual C++ の実行時の部品を、zip の外から借りていないか

    開発機にも CI の Windows にも再頒布可能パッケージが入っていて、積み忘れても動いてしまう
    入っていない機械では、自己診断にすらたどり着かずに起動の時点で落ちる
    """

    def _bundle(self, tmp_path: Path) -> Path:
        bundle = tmp_path / "展開 先" / "Sashimono"
        (bundle / "_internal" / "PySide6").mkdir(parents=True)
        (bundle / "_internal" / "VCRUNTIME140.dll").write_bytes(b"MZ")
        (bundle / "_internal" / "PySide6" / "MSVCP140.dll").write_bytes(b"MZ")
        return bundle

    def test_parts_from_inside_pass(self, tmp_path: Path) -> None:
        # 配布版の中から読んだ部品を外から借りたと見ると、自己診断のこの項目が [NG] になり、
        # 正しく積んだ zip まで確かめで落ちる
        from sashimono.selfcheck import vc_runtime_report

        bundle = self._bundle(tmp_path)
        loaded = [
            bundle / "_internal" / "VCRUNTIME140.dll",
            bundle / "_internal" / "PySide6" / "MSVCP140.dll",
            Path(r"C:\Windows\System32\kernel32.dll"),
        ]
        assert "中の 2 個" in vc_runtime_report(loaded, bundle)

    def test_an_outside_copy_of_a_bundled_part_passes(self, tmp_path: Path) -> None:
        """同じ名前を配布版が持っていれば、入っていない機械ではそちらが読まれる"""
        from sashimono.selfcheck import vc_runtime_report

        bundle = self._bundle(tmp_path)
        loaded = [
            bundle / "_internal" / "VCRUNTIME140.dll",
            Path(r"C:\Windows\System32\msvcp140.dll"),
        ]
        assert "msvcp140.dll" in vc_runtime_report(loaded, bundle)

    def test_a_part_only_windows_has_fails(self, tmp_path: Path) -> None:
        # 配布版に無い部品を Windows から借りて通すと、再頒布可能パッケージの無い機械で
        # 起動しない zip を配る
        from sashimono.selfcheck import vc_runtime_report

        bundle = self._bundle(tmp_path)
        loaded = [
            bundle / "_internal" / "VCRUNTIME140.dll",
            Path(r"C:\Windows\System32\concrt140.dll"),
        ]
        with pytest.raises(RuntimeError, match=r"concrt140\.dll"):
            vc_runtime_report(loaded, bundle)

    def test_nothing_counted_is_not_taken_as_fine(self, tmp_path: Path) -> None:
        """配布版の Python 自身が vcruntime140.dll を読む 数えられないのに通すと何も見ていない"""
        from sashimono.selfcheck import vc_runtime_report

        with pytest.raises(RuntimeError, match="数えられない"):
            vc_runtime_report([Path(r"C:\Windows\System32\kernel32.dll")], self._bundle(tmp_path))

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows の DLL の一覧を読む")
    def test_this_process_is_counted(self) -> None:
        # 読み込んだ DLL を数えられないと、配布版の自己診断のこの項目が「数えられない」で落ちる
        from sashimono.selfcheck import VC_RUNTIME_PREFIXES, loaded_modules

        names = [path.name.lower() for path in loaded_modules()]
        assert any(name.startswith("python3") for name in names)
        assert any(name.startswith(VC_RUNTIME_PREFIXES) for name in names)

    def test_development_is_not_judged(self) -> None:
        # 開発環境の Python は再頒布可能パッケージ込みで入っていて、照らす配布版が無い
        from sashimono.selfcheck import _vc_runtime

        assert "開発環境" in _vc_runtime()


class TestTheEncodeCheckNeedsNoGL:
    """GPU の無い機械でも FFmpeg の部品は確かめる 書き出す項目は GL で先に落ちる"""

    def test_it_encodes_into_a_japanese_folder(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # ASCII の名前の置き場でだけ符号化すると、パスを狭い文字コードで渡す部品の積み違えを
        # 見逃し、ユーザー名が日本語の人の一時フォルダや書き出し先で落ちる zip を配る
        # 返す文に名前を入れるだけでも通らないよう、FFmpeg へ渡したパスそのものを見る
        import av

        from sashimono.selfcheck import JAPANESE_FOLDER, _encode

        opened: list[str] = []
        real_open = av.open

        def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(av, "open", spy)
        assert " " in JAPANESE_FOLDER and not JAPANESE_FOLDER.isascii()
        assert JAPANESE_FOLDER in _encode()
        # 書く 1 回と読み戻す 1 回の両方が、日本語と空白を含む置き場の同じファイルを通る
        assert len(opened) == 2 and opened[0] == opened[1], opened
        assert Path(opened[0]).parent.name == JAPANESE_FOLDER
        assert not Path(opened[0]).name.isascii()

    def test_it_does_not_touch_gl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 符号化の項目が GL を使うと、GPU の無い機械では FFmpeg の DLL の積み忘れと
        # GL が無いだけとを分けられず、まっさらな機械の確かめがこの項目で落ちる
        from sashimono import selfcheck

        def no_gl(*args: object, **kwargs: object) -> None:
            raise AssertionError("GL を使った")

        monkeypatch.setattr("sashimono.engine.gpu.OffscreenGLContext", no_gl)
        monkeypatch.setattr("sashimono.engine.gpu.context.OffscreenGLContext", no_gl)
        assert "読み戻せた" in selfcheck._encode()


class TestTheBuildIsPinnedToTheList:
    """CI のまっさらな機械で組むときは、一覧（THIRD_PARTY_NOTICES.md）の版に留めて入れる

    依存は下限だけなので、留めないとその日の最新が入る av 19 が出た日に、写しの無い
    DLL（libvmaf）を積み、一覧と版が食い違って組み立てが止まった（Issue #33 の CI）
    """

    @pytest.fixture
    def notices(self) -> ModuleType:
        spec = importlib.util.spec_from_file_location(
            "package_notices", ROOT / "tools" / "package_notices.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_the_listed_packages_are_pinned(self, notices: ModuleType) -> None:
        # 一覧の版に留めないと、その日の最新（av 19 など）が入って写しの無い DLL を積み、
        # 一覧と版が食い違って CI の組み立てが止まる
        lines = notices.constraints(notices.NOTICES_SOURCE.read_text(encoding="utf-8"))
        names = {line.split("==")[0] for line in lines}
        assert {"av", "pyside6-essentials", "cryptography", "pyinstaller"} <= names
        assert all(re.fullmatch(r"[a-z0-9-]+==\d[0-9A-Za-z.!+]*", line) for line in lines), lines

    def test_the_file_table_is_not_taken_for_packages(self, notices: ModuleType) -> None:
        # 同梱のファイルの表（| `LICENSE.txt` | 説明 |）も 1 列目が ` で始まる 版の形でない
        # 行まで制約にすると、uv が制約を読めずに止まる
        table = "| `LICENSE.txt` | 本体の使用許諾 |\n| `av`（PyAV） | 18.1.0 | BSD |\n"
        assert notices.constraints(table) == ["av==18.1.0"]

    def test_they_are_written_before_any_dependency_is_installed(self, tmp_path: Path) -> None:
        """制約は依存を何も入れていない Python で書ける

        CI は最初の ``uv pip install`` から制約を使う 依存を読む道具で書くと、制約の無い
        導入を先に通すことになり、その日の新しい依存が壊れていると制約まで届かない
        依存を読めない Python（-I で site を切る）で走らせて確かめる
        """
        target = tmp_path / "build" / "constraints.txt"
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                str(ROOT / "tools" / "package_notices.py"),
                "--write-constraints",
                str(target),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert "av==" in target.read_text(encoding="utf-8")

    def test_pip_is_installed_at_the_listed_version_or_the_zip_build_stops(
        self, notices: ModuleType
    ) -> None:
        """依存では入らないが積む pip を、一覧の版で入れる要件にする（PR #241 のレビュー P1）

        pip は Python に最初から入っていて、制約では入れ直されない 一覧の版とずれたまま
        積むと、使用許諾の版の照合で zip の組み立てが止まる
        """
        table = notices.NOTICES_SOURCE.read_text(encoding="utf-8")
        wanted = notices.requirements(table)
        assert wanted == [f"pip=={notices.listed_versions(table)['pip']}"]

    def test_a_beside_package_missing_from_the_list_stops_it(self, notices: ModuleType) -> None:
        # 版を決められない物を入れると、何を積んだかを一覧と照らせない
        with pytest.raises(ValueError, match="pip"):
            notices.requirements("| `av`（PyAV） | 18.1.0 | BSD |\n")

    def test_every_bundled_package_is_pinned_or_a_dependency(
        self, builder: ModuleType, notices: ModuleType
    ) -> None:
        """必ず積む包みは、依存（版は制約で留まる）か、一覧の版で明示して入れる物のどちらか

        どちらでもない包み（Python に最初から入っている pip など）は、CI の機械が持っている
        版のまま積まれ、一覧と食い違って組み立てが止まる 必ず積む包みを足したら、ここで分かる
        SHARED_WITH_ADD_ONS は入っているときだけ積むので見ない
        """
        import tomllib

        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        declared = [*project["dependencies"], *project["optional-dependencies"]["dev"]]
        dependencies = {
            notices.canonical_name(re.match(r"[A-Za-z0-9_.\-]+", spec).group(0))  # type: ignore[union-attr]
            for spec in declared
        }
        for package in (*builder.COLLECTED_PACKAGES, *builder.ALWAYS_BUNDLED):
            name = notices.canonical_name(package)
            assert name in dependencies or name in notices.INSTALLED_BESIDE, package

    def test_the_builder_reads_the_same_list(self, builder: ModuleType) -> None:
        # 制約を書く道具と、組み立てで一覧と照らす道具が別々に読むと、表の読み方がずれる
        assert builder.listed_versions.__module__ == "package_notices"
        assert builder.canonical_name.__module__ == "package_notices"


class TestTheSoftwareGLIsLeftOut:
    def test_qts_software_gl_is_not_shipped(self, builder: ModuleType) -> None:
        """Qt のソフトウェアの GL（opengl32sw.dll 20 MB）は積まない

        取れるのは OpenGL 3.0 までで描画に要る 4.1 に届かず、描く関数は PyOpenGL が
        Windows の opengl32.dll から引くので、Qt がこちらで作ったコンテキストへ届かない
        積んでいても GPU の無い機械で描けないことは変わらない
        """
        assert "PySide6/opengl32sw.dll" in builder.UNUSED_QT_PARTS


#: PyInstaller 6 が --onedir の引数から作る spec の終わり（exe と COLLECT） 書き足す相手の形
_SPEC_TAIL = """exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Sashimono',
    debug=False,
    console=False,
    version='C:/w/version_info.txt',
    icon=['C:/s/sashimono.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name='Sashimono',
)
"""


class TestTheCliExecutable:
    """配る zip に端末用の Sashimono-cli.exe を足す（#505）

    窓のアプリの Sashimono.exe は、端末から打っても端末が終わりを待たず、標準出力も届かない
    同じ部品を分け合うコンソールのアプリを隣に置き、端末とバッチから CLI を使えるようにする
    """

    def test_the_spec_gets_a_small_console_relay_in_the_same_collect(
        self, builder: ModuleType
    ) -> None:
        """端末用の exe は標準の部品だけの組み立てで、本体と同じ COLLECT に入る

        本体の組み立て（a と pyz）で作ると本体の書庫をまるごと抱えて zip が 15 MB 増え、
        別に COLLECT すると _internal が 2 組になる
        """
        spec = builder.with_cli_executable(
            _SPEC_TAIL, Path("C:/w/version_info_cli.txt"), Path("C:/s/relay.py")
        )
        main, cli = spec.split("cli_exe = EXE(")
        assert "console=False," in main and "name='Sashimono'," in main
        assert "relay = Analysis(\n    ['C:/s/relay.py']," in main
        assert "relay_pyz = PYZ(relay.pure)" in main
        # 外す物は本体と同じ 組む機械の .venv の部品を中継役にだけ積まない
        relay_part = main[main.index("relay = Analysis(") :]
        assert "'yaml'" in relay_part and "'pywintypes'" in relay_part
        assert "    relay_pyz,\n    relay.scripts,\n" in cli and "a.scripts" not in cli
        assert "console=True," in cli and "name='Sashimono-cli'," in cli
        assert "version='C:/w/version_info_cli.txt'," in cli
        assert "    exe,\n    cli_exe,\n    a.binaries,\n    a.datas,\n" in spec
        assert "    relay.binaries,\n    relay.datas,\n" in spec
        assert spec.count("COLLECT(") == 1
        # 書き足した spec は Python として読める（組み立てで初めて落ちない）
        compile(spec, "Sashimono.spec", "exec")

    def test_a_version_path_with_an_apostrophe_is_read(self, builder: ModuleType) -> None:
        """PyInstaller は場所を %r で書く アポストロフィを含む場所は二重引用符になる

        引用符を決め打ちで探すと、O'Connor のような利用者の名前の場所で組めない
        """
        tail = _SPEC_TAIL.replace(
            "version='C:/w/version_info.txt',", 'version="C:/Users/O\'Connor/w/version_info.txt",'
        )
        spec = builder.with_cli_executable(
            tail, Path("C:/Users/O'Connor/w/version_info_cli.txt"), Path("C:/s/relay.py")
        )
        cli = spec.split("cli_exe = EXE(")[1]
        assert 'version="C:/Users/O\'Connor/w/version_info_cli.txt",' in cli
        compile(spec, "Sashimono.spec", "exec")

    def test_the_relay_is_the_shipped_script(self, builder: ModuleType) -> None:
        # 中継役の場所を書き違えると、組み立てが見つからない台本で止まるか、別の物を配る
        assert builder.RELAY_SCRIPT == ROOT / "src" / "sashimono" / "cli" / "relay.py"
        assert builder.RELAY_SCRIPT.is_file()

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("exe = EXE(", "program = EXE("),
            ("console=False,", "console=None,"),
            ("coll = COLLECT(\n    exe,", "coll = COLLECT(\n    a.binaries,"),
            ("    pyz,\n    a.scripts,", "    a.scripts,"),
            ("    version='C:/w/version_info.txt',\n", ""),
        ],
    )
    def test_a_spec_in_another_shape_stops_the_build(
        self, builder: ModuleType, old: str, new: str
    ) -> None:
        # PyInstaller の spec の書き方が変わったとき、端末用の exe を黙って落として配らない
        with pytest.raises(ValueError):
            builder.with_cli_executable(_SPEC_TAIL.replace(old, new), Path("v.txt"))

    def test_build_only_options_stay_out_of_the_spec(self, builder: ModuleType) -> None:
        # spec を作る所へ組み立てだけの引数を渡すと断られ、spec を渡す組み立てへ spec を作る
        # 引数を渡しても断られる 分け損ねると組み立てが始まらない
        arguments = builder.pyinstaller_arguments(Path("w"), Path("d"))
        made = builder.makespec_arguments(arguments)
        assert not set(made) & set(builder.BUILD_OPTIONS)
        assert "w" in made  # --specpath の値は残る
        assert "--windowed" in made and "--version-file" in made
        built = builder.build_arguments(Path("w/Sashimono.spec"), Path("w"), Path("d"))
        assert built[-1] == str(Path("w/Sashimono.spec"))
        assert {"--noconfirm", "--clean", "--workpath", "--distpath"} <= set(built)

    def test_the_cli_exe_has_its_own_name_in_the_properties(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """エクスプローラーと署名の表示で 2 つの exe を見分けられるよう、名前と説明だけを変える"""
        versioninfo = pytest.importorskip("PyInstaller.utils.win32.versioninfo")
        builder.write_version_file(tmp_path)
        info = versioninfo.load_version_info_from_text_file(
            str(tmp_path / builder.CLI_VERSION_FILE_NAME)
        )
        strings = {entry.name: entry.val for entry in info.kids[0].kids[0].kids}
        assert strings["OriginalFilename"] == "Sashimono-cli.exe"
        assert strings["InternalName"] == "Sashimono-cli"
        assert strings["FileDescription"] == builder.CLI_FILE_DESCRIPTION
        assert strings["ProductName"] == builder.PRODUCT_NAME

    @staticmethod
    def _pe(subsystem: int) -> bytes:
        data = bytearray(512)
        data[0:2] = b"MZ"
        data[0x3C:0x40] = (0x80).to_bytes(4, "little")
        data[0x80:0x84] = b"PE\0\0"
        start = 0x80 + 24 + 68
        data[start : start + 2] = subsystem.to_bytes(2, "little")
        return bytes(data)

    def test_the_subsystem_is_read_from_the_header(self, builder: ModuleType) -> None:
        # 窓のアプリのまま組んだ端末用の exe は、端末が待たずに戻るので結果を受け取れない
        assert builder.pe_subsystem(self._pe(builder.CONSOLE_SUBSYSTEM)) == 3
        assert builder.pe_subsystem(self._pe(builder.GUI_SUBSYSTEM)) == 2
        with pytest.raises(ValueError):
            builder.pe_subsystem(b"MZ" + bytes(510))

    def test_the_cli_exe_is_placed_beside_the_app(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """記録の上で端末用の exe も直下に置く _internal の下と書くと部品の一覧が無い所を指す"""
        record = tmp_path / "record"
        record.mkdir()
        entries = [
            ("Sashimono.exe", str(record / "Sashimono.exe"), "EXECUTABLE"),
            ("Sashimono-cli.exe", str(record / "Sashimono-cli.exe"), "EXECUTABLE"),
        ]
        (record / "COLLECT-00.toc").write_text(repr((entries,)), encoding="utf-8")
        (record / "PYZ-00.toc").write_text(repr(("x", [])), encoding="utf-8")
        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        for name in builder.EXECUTABLES:
            (bundle / name).write_bytes(b"MZ")
        data = builder.bundle_record(bundle, record, owners={})
        assert data["files"] == {"Sashimono-cli.exe": "build", "Sashimono.exe": "build"}
        assert builder.untracked_files(bundle, record) == []

    def test_the_readme_names_the_cli_exe(self, builder: ModuleType) -> None:
        # 配る zip の説明に無いと、端末から使う人が窓の Sashimono.exe を打って結果を受け取れない
        assert "Sashimono-cli.exe" in builder.README_TEXT


class TestTheMcpCheckOfTheZip:
    """配る exe の --mcp が標準入出力で答えるかの確かめ（#559 ``build_package.mcp_failures``）"""

    def _answer(self, stdout: bytes, code: int = 1) -> Any:
        def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
            assert command[1:] == ["--mcp"]
            assert b'"method": "initialize"' in options["input"]
            return subprocess.CompletedProcess(command, code, stdout, b"")

        return run

    def test_an_answer_to_initialize_passes(self, builder: ModuleType) -> None:
        """アプリの居ない確かめの機械では初期化は断られる 断りで答えれば標準入出力は使えている
        これを落とすと、配る exe が繋がるのに組み立てが止まる
        """
        line = b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "x"}}\n'
        assert builder.mcp_failures(Path("Sashimono.exe"), ".", run=self._answer(line)) == []

    @pytest.mark.parametrize("stdout", [b"", b"not json\n", b'{"id": 2}\n'])
    def test_no_answer_fails(self, builder: ModuleType, stdout: bytes) -> None:
        """窓のアプリとして組んだ exe が標準入出力を使えないまま配られると、
        外の AI から繋がらない
        """
        failures = builder.mcp_failures(Path("Sashimono.exe"), ".", run=self._answer(stdout, 2))
        assert failures and "--mcp" in failures[0]
