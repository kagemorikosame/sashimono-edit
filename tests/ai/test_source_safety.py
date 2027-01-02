"""AI の道具は元の素材を壊さない（#341 D3）

確かめたこと（2026-10-14 ``ai/operations.py`` を読んで、書き込む道具を全部数えた）

- 変える道具は 35 個 どれも ``host.apply_commands`` か ``Document`` の取り消しを通して
  プロジェクト（メモリの中）だけを変える ファイルへ書く道具は 0 個
- 2026-10-15 に保存と書き出し（B1 #327）を足した ファイルへ書く道具は 5 個（上書き保存・
  名前を付けて保存・書き出し・字幕の書き出し・静止画の保存）になった どれも取り消せない
  操作で、毎回確かめ、書くのはホスト（画面の〔保存〕・書き出しの窓・字幕の〔書き出し…〕・
  〔静止画を保存…〕と同じ処理）に頼む 道具のコードはファイルを書かない
  書き出しを止める道具（cancel_export）は作品もファイルも変えない（書きかけを捨てるだけ）
- ファイルに触るのは読む所だけ ``import_media`` が素材を読み（``host.probe``）、波形と
  控えを予約する（書く先は本人のキャッシュの置き場で、素材の隣ではない）
- 消す道具が消すのは、プロジェクトの中のクリップ（と、クリップが持つ縁取りの層）だけ
  素材を素材一覧から外す・トラックやシーンを消す道具は無い
- 2026-10-17 に目印（マーカー）を置く・直す・消す道具を足した（#330） 消すのは目盛りの目印で、
  これもプロジェクトの中だけを変え、取り消し 1 回で戻る
- 2026-10-17 に保存した見た目と棚を当てる・置く道具を足した（#328） プリセットとエイリアスの
  置き場・棚・``.exo`` は読むだけで、置き場の保存・名前の変更・削除の道具は無い
  （2026-10-17 本人の決定 AI は読むだけ）
- 2026-10-20 にナレーションの道具を足した（#335） 書くのは作品のフォルダの narration の
  新しい名前の WAV だけで、取り消せない操作として毎回確かめる 前に作った WAV も素材も書き換えない
- 2026-10-20 に画面の操作と同じ道具を足した（#349） 消す物が増えた どれも画面の同じ操作と
  同じ命令で、プロジェクトの中だけを変え、取り消し 1 回で戻る ファイルには触らない
  - クリップの中の物 エフェクト（最初から持つ欄は外せない）・キーフレーム
  - 素材に付いた字幕の 1 枚（分割・結合・削除 字幕パネルの右クリックと同じ）
  - 空のトラック（クリップのあるトラックは画面と同じく断る 中身ごとは消さない）
  - どこにも置かれていないシーン（置いてあれば断る）
  - どこにも使っていない素材を素材一覧から外す（使っていれば断る ファイルは消さない）
  消す範囲を広げても、中身のあるトラック・置いたシーン・使っている素材は消えない 消せるのは
  空になった入れ物だけで、クリップを消す道具（#341）より先へは届かない

ここではそれを試験で押さえる 新しく道具を足して崩れたら落ちる
"""

from __future__ import annotations

import ast
import builtins
import importlib
import io
import os
import pkgutil
import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import sashimono.ai.bridge
import sashimono.ai.contract
import sashimono.ai.operations
import sashimono.ai.ops
import sashimono.ai.safety
import sashimono.ui.main_window
from sashimono.ai.host import ToolError
from sashimono.ai.operations import OPERATIONS, find_operation
from sashimono.ai.safety import Safety
from sashimono.core.model import MediaItem, Transcript
from tests.ai.conftest import FakeHost, make_loaded
from tests.ai.pending import run_now

#: 変える道具の一覧（数えた物） 足すときは、何を変えるかを確かめてからここへ足す
#: 「元に戻す」で戻らない物は Safety.IRREVERSIBLE にして、ここではなく確かめの側へ入れる
UNDOABLE_TOOLS = frozenset(
    {
        # 素材・トラック・プロジェクトの設定
        "import_media",
        "relink_media",
        "place_media",
        "add_track",
        "set_track_state",
        "set_track_height",
        "set_resolution",
        # 置く
        "add_text",
        "add_shape",
        "add_transition",
        "add_scene",
        "place_scene",
        "place_subtitles",
        "duplicate_clips",
        # 切る・動かす・消す
        "split_clip",
        "trim_clip",
        "move_clip",
        "move_clips",
        "delete_clip",
        "delete_clips",
        "cut_range",
        "jet_cut",
        # 言いよどみ（#414） 無音カットと同じ RippleCut を積むだけ
        "cut_fillers",
        # つなぎ目（#332） 場面切り替えを置き、拡大率と音量フェードの欄を変えるだけ
        "smooth_cuts",
        "group_clips",
        "ungroup_clips",
        # 見た目
        "set_clip_property",
        # 再生速度（#332） クリップ自身の速度と長さだけを変える
        "set_speed",
        "add_effect",
        "add_stroke",
        "remove_stroke",
        "move_stroke",
        "set_stroke_enabled",
        "set_param",
        "add_keyframe",
        # 強調の動き（#331） 配置の値の線とランダム移動の幅の線だけを変える
        "emphasize",
        # 縦動画への作り替え（#334） 解像度と、配置とテキストの欄の値の線だけを変える
        "reframe",
        # 字幕
        "set_subtitle_text",
        "replace_subtitle_text",
        "clean_subtitles",
        "transcribe",
        # 話者の分離（#323） 字幕の行の話者だけを変える 素材は読むだけで、モデルは本人の
        # Hugging Face の置き場へ落とす（作品の外のファイルは書かない）
        "separate_speakers",
        "rename_speaker",
        "set_subtitle_speaker",
        # 音量とミックス（#329） 音量の欄・音量の線・置く命令だけを使う 測るのは裏の検査で
        # ファイルへは書かない
        "set_volume",
        "duck_audio",
        "normalize_loudness",
        "place_sound",
        # 色と雑音の自動補正（#336） 素材はサムネイルと波形を読むだけ クリップにエフェクトを
        # 積むか、その値を変えるだけで、元の素材は変えない
        "auto_color",
        "reduce_noise",
        # 画面の操作と同じ道具（#349） どれも画面と同じ命令で、取り消し 1 回で戻る
        "cut_clips",
        "paste_clips",
        "remove_track",
        "rename_track",
        "move_track",
        "rename_scene",
        "remove_scene",
        # 素材一覧から外すだけ（使っていれば断る） ファイルは消さない
        "remove_media",
        # 素材に置き方の既定を覚える・消す（#524） 作品の中だけ ファイルにも本人の置き場にも触らない
        "set_media_defaults",
        # このコマで止める（#525） 割って後ろの絵を止めるだけ ファイルは作らない
        "freeze_frame",
        "set_work_area",
        "add_filter",
        "add_group_control",
        "add_camera_control",
        "add_random_props",
        "add_model_file",
        "add_scenery",
        "remove_effect",
        "move_effect",
        "set_effect_enabled",
        "remove_keyframe",
        "clear_keyframes",
        "split_subtitle",
        "merge_subtitles",
        "delete_subtitle",
        # 字幕の行の時刻だけを変える（#426） 波形は読むだけ
        "retime_subtitles",
        # 作品の設定・置き方の方式・置く・揃える（#349） どれも画面と同じ命令で取り消し 1 回
        "switch_layer_mode",
        "set_project_settings",
        # カスタムオブジェクトを置く 置き場のスクリプトは読むだけ
        "add_custom_object",
        "align_clip",
        "use_standard_layout",
        # 目印（#330） プロジェクトの中の目印だけを変える 素材にもファイルにも触らない
        "add_markers",
        "update_marker",
        "delete_markers",
        # タイムラインのメモ（#691） 作品の中の覚え書きで、ファイルには触らない
        "add_notes",
        "update_note",
        "delete_notes",
        # 保存した見た目と棚（#328） 置き場と棚のファイルは読むだけ プロジェクトの中のクリップ
        # （と、棚や .exo が指す素材の登録）だけを変え、取り消し 1 回で戻る
        "apply_preset",
        "place_alias",
        "place_template",
        "apply_template",
        "import_objects",
        # 履歴 人のメニューと同じ履歴を辿るだけ 戻した物もやり直した物も、もう 1 回で戻る（#333）
        "undo",
        "redo",
        # 書き出しを止める 作品もファイルも変えず、書きかけを捨てるだけ もう 1 度書き出せば
        # 同じ物ができるので、取り消せない操作の毎回の確かめは要らない
        "cancel_export",
    }
)

#: ファイルへ書く道具（数えた物） どれも取り消せない操作で、確かめの側（test_safety.py
#: test_save_and_export.py）で押さえる 足すときは、書く場所を pinned_place か書き出しの
#: 片付け（ui/ai_export.py）に通してからここへ足す
FILE_WRITING_TOOLS = frozenset(
    {
        "save_project",
        "save_project_as",
        "export_video",
        "export_subtitles",
        "save_snapshot",
        # ナレーション（#335） 作品のフォルダの narration へ新しい名前の WAV を書く
        "generate_narration",
        # 静止画を素材にする（#525） 作品のフォルダの stills へ新しい名前の PNG を書く
        "snapshot_to_media",
        # 持ち出し用パッケージ（#423） 書き出し先のフォルダを持ったまま書く（ui/main_window.py
        # の _start_package_export が pinned に通す）
        "export_package",
    }
)

#: 今の作品を閉じて差し替える道具（#349 開く・新規） ファイルは書かず読むだけだが、
#: 取り消しで前の作品へ戻れないので取り消せない操作 毎回確かめる（2026-10-20 利用者の決定）
#: 持ち出し用パッケージを開く（#423）も、展開した作品へ差し替えるのでここに入る
PROJECT_REPLACING_TOOLS = frozenset({"open_project", "new_project", "open_package"})

#: 道具のコードがホストに書かせる口と、それを呼んでよい道具の関数
#: 道具の関数の外（読む道具・編集の道具）から呼ぶと、確かめを通らずにファイルを書く
_HOST_WRITERS = {
    "_save_project": {"write_project"},
    "_save_project_as": {"write_project"},
    "_export_video": {"start_export"},
    "_export_package": {"start_package_export"},
    "_export_subtitles": {"write_subtitles"},
    "_save_snapshot": {"write_snapshot"},
    # ナレーション（#335） 声を作り終えてから書く所 AI の道具と人の窓が同じ関数を通る
    "write_and_place_narration": {"make_narration_folder", "write_narration"},
    # 静止画を素材にする（#525） AI の道具と人のメニューが同じ関数を通る
    "write_and_import_still": {"make_still_folder", "write_snapshot"},
}
#: 上のうち、道具の本体（Operation.approved）ではなく、本体と人の窓が分け合う書く所
#: 値は呼んでよい道具の本体と、人の窓の関数（どちらも許した中身を渡す）
_SHARED_WRITERS = {
    "write_and_place_narration": (
        # AI の道具 声を待った後の続き（本体の中の関数）から呼ぶ
        frozenset({"_generate_narration", "_place_when_made"}),
        # 人の窓〔ナレーションを作る…〕 窓の OK で採った確かめの中身を渡す
        frozenset({"_check_narration"}),
    ),
    "write_and_import_still": (
        # AI の道具 確かめた後の本体
        frozenset({"_snapshot_to_media"}),
        # 人のメニュー〔静止画を素材にする〕〔静止画をタイムラインへ置く〕 書く先の身元は
        # メニューを押した所で採る
        frozenset({"still_to_media"}),
    ),
}

#: 道具のコードが呼んではいけない、ファイルを書く・消す・動かす呼び出し
_WRITING_CALLS = frozenset(
    {
        "open",
        "write_text",
        "write_bytes",
        "write_atomic",
        "write_atomic_bytes",
        "unlink",
        "rename",
        "rmdir",
        "rmtree",
        "touch",
        "mkdir",
        "remove",
        "removedirs",
        "truncate",
        "copyfile",
        "copy2",
        "move",
        "save",
        "save_project",
        "copy_atomic",
    }
)

#: 道具が使ってよい、消す編集の命令 どれもプロジェクトの中だけを変え、取り消し 1 回で戻る
#: クリップ（と、その縁取りの層）・目印（RemoveMarkers #330）
#: タイムラインのメモ（RemoveNotes #691）
#: 画面と同じ道具（#349）で、クリップの中のエフェクトとキーフレーム・字幕の 1 枚・空のトラック・
#: 置いていないシーン・使っていない素材の素材一覧の行（RemoveMedia ファイルは消さない）を足した
#: 入れ物の 3 つ（トラック・シーン・素材）は、中身があれば道具が断る（下の試験が見張る）
_ALLOWED_REMOVALS = frozenset(
    {
        "RemoveClip",
        "RemoveClips",
        "RemoveStroke",
        "RippleCut",
        "RemoveMarkers",
        "RemoveNotes",
        "RemoveEffect",
        "RemoveKeyframe",
        "RemoveSegment",
        "RemoveTrack",
        "RemoveScene",
        "RemoveMedia",
    }
)


def _source(module: object) -> ast.Module:
    path = getattr(module, "__file__", None)
    assert isinstance(path, str)
    return ast.parse(Path(path).read_text(encoding="utf-8"))


def _tool_modules() -> list[ModuleType]:
    """道具のコードを持つモジュール operations と、分野ごとに切り出した ops の下の全部（#503）

    名前を並べずに ops のフォルダから集める 分野を足すたびに並べ直すと、足し忘れた分野の
    道具が書く・消す命令を使っても、ここの見張りに掛からない
    契約（contract 操作を動かす ``run`` と ``Operation.start``）と ops の頭（``__init__``
    iter_modules は子だけを並べる）も入れる 外すと、どの操作も通る所に書く命令が入っても見えない
    """
    package = sashimono.ai.ops
    return [
        sashimono.ai.operations,
        sashimono.ai.contract,
        package,
        *(
            importlib.import_module(f"{package.__name__}.{info.name}")
            for info in pkgutil.iter_modules(package.__path__)
        ),
    ]


def _tool_source() -> ast.Module:
    """道具のコードを 1 つの木にまとめる

    まとめた木では関数を名前で見分けるので、同じ名前の関数がモジュールをまたいで 2 つあると
    片方の記録が上書きされ、数えていない呼び手が見張りを通る 重なりは
    ``test_tool_functions_have_distinct_names`` が断る
    """
    return ast.Module(
        body=[node for module in _tool_modules() for node in _source(module).body],
        type_ignores=[],
    )


def _called_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
            # os.replace / os.rename は名前だけでは dataclasses.replace と見分けられない
            if isinstance(func.value, ast.Name) and func.value.id in {"os", "shutil"}:
                names.add(f"{func.value.id}.{func.attr}")
    return names


def _callers(tree: ast.Module, name: str) -> set[str]:
    """``name`` を呼ぶ関数の名前（入れ子の関数は、外の関数と自分の両方で数える）"""
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and name in _called_names(ast.Module(body=node.body, type_ignores=[]))
    }


class TestCounted:
    def test_the_tools_that_change_things_are_the_ones_counted(self) -> None:
        # 壊れると、確かめていない変える道具が増え、元の素材やファイルに触るかを誰も見ていない
        changing = {operation.name for operation in OPERATIONS if operation.writes}
        undoable = {
            operation.name for operation in OPERATIONS if operation.safety is Safety.UNDOABLE
        }
        assert undoable == UNDOABLE_TOOLS
        # 取り消せない道具は、確かめの側（test_safety.py）で押さえる
        irreversible = {operation.name for operation in OPERATIONS if operation.irreversible}
        assert changing - undoable == irreversible
        assert irreversible == FILE_WRITING_TOOLS | PROJECT_REPLACING_TOOLS

    def test_only_the_counted_tools_ask_the_host_to_write(self) -> None:
        # 壊れると、確かめを通らない道具（読む道具や編集の道具）から作品の保存や書き出しを
        # 呼べ、「変更を自動で承認」の人の作品や書き出し先を黙って上書きする
        tree = _tool_source()
        writers = {name for names in _HOST_WRITERS.values() for name in names}
        found: dict[str, set[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                called = _called_names(ast.Module(body=node.body, type_ignores=[])) & writers
                if called:
                    found[node.name] = called
        assert found == _HOST_WRITERS
        # 書く道具は、人が許した確かめの中身を受け取る本体（approved）で書く 受け取らずに
        # 書く先の身元を採り直すと、照らし合わせの後の変更を受け入れる（#327 Codex の P2）
        handlers: dict[str, str] = {}
        for operation in OPERATIONS:
            if operation.name in FILE_WRITING_TOOLS:
                assert operation.approved is not None, operation.name
                handlers[operation.name] = operation.approved.__name__
        bodies = {name for tools, _window in _SHARED_WRITERS.values() for name in tools}
        assert set(handlers.values()) == (set(_HOST_WRITERS) - set(_SHARED_WRITERS)) | (
            bodies & set(handlers.values())
        )
        # 分け合う書く所を呼ぶのは、決めた道具の本体（と本体の中の続き）と人の窓だけ
        # ほかから呼ぶと、確かめを通らずに作品のフォルダへ書ける
        for shared, (tools, window) in _SHARED_WRITERS.items():
            assert _callers(tree, shared) == tools
            assert _callers(_source(sashimono.ui.main_window), shared) == window
            assert tools & set(handlers.values())
        # 本体の中で書く先の身元を採り直さない（確かめの中身の身元で照らす）
        tree = _tool_source()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in _HOST_WRITERS:
                called = _called_names(ast.Module(body=node.body, type_ignores=[]))
                assert "expect_now" not in called, node.name

    @pytest.mark.parametrize("module", [*_tool_modules(), sashimono.ai.bridge, sashimono.ai.safety])
    def test_no_tool_code_writes_files(self, module: object) -> None:
        # 壊れると、AI の道具が元の素材や作品のファイルを書き換え、「元に戻す」で戻らない
        # 書く道具（保存・書き出し #327）も、ここでは書かずにホストへ頼む（数えた口だけ
        # test_only_the_counted_tools_ask_the_host_to_write） 取り消せない操作として確かめを
        # 通し、書く場所は pinned_place を通す
        called = _called_names(_source(module))
        writing = called & (_WRITING_CALLS | {f"os.{name}" for name in ("replace", "rename")})
        writing |= {name for name in called if name.startswith("shutil.")}
        assert writing == set()

    def test_tool_functions_have_distinct_names(self) -> None:
        # 重なると、まとめた木で後の関数が先の記録を上書きし、書く口を呼ぶ数えていない関数が
        # 見張りを通る（呼び手の集合でも 1 つにまとまる）
        names = [
            node.name
            for module in _tool_modules()
            for node in _source(module).body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        ]
        repeated = sorted({name for name in names if names.count(name) > 1})
        assert repeated == [], f"モジュールをまたいで同じ名前の関数があります: {repeated}"

    def test_tools_only_remove_what_was_counted(self) -> None:
        # 壊れると、数えていない消す命令を道具が使い、確かめていない物（素材のファイルの
        # 扱い・中身のある入れ物）を AI が消せる
        tree = _tool_source()
        used = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id.startswith(("Remove", "Ripple"))
        }
        assert used <= _ALLOWED_REMOVALS


# --- 実際に消して、素材のファイルと素材一覧が残ることを見る ---


@pytest.fixture
def original(tmp_path: Path) -> Path:
    path = tmp_path / "元の素材.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)))
    return path


@pytest.fixture
def on_disk(video_media: MediaItem, transcript: Transcript, original: Path) -> FakeHost:
    """素材がディスクにある作品"""
    return FakeHost(make_loaded(replace(video_media, path=original), transcript))


@pytest.fixture
def no_file_writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """道具を動かす間、ファイルを書く・消す・動かす呼び出しが来たら記録して断る

    断るだけでなく記録もするのは、道具の側が例外を握り潰しても、試験が気付けるように
    """
    attempts: list[str] = []
    real_open = builtins.open

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            attempts.append(f"open({file!r}, {mode!r})")
            raise PermissionError("試験: 道具がファイルを書こうとした")
        return real_open(file, mode, *args, **kwargs)

    def refuse(name: str) -> Any:
        def refused(*arguments: Any, **_options: Any) -> None:
            attempts.append(f"{name}{arguments!r}")
            raise PermissionError(f"試験: 道具が {name} を呼んだ")

        return refused

    # Path.write_bytes などは io.open を呼ぶ 片方だけ見張ると、そちらを通る書き込みを見落とす
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    for name in ("remove", "unlink", "replace", "rename", "rmdir"):
        monkeypatch.setattr(os, name, refuse(f"os.{name}"))
    for name in ("rmtree", "move", "copyfile", "copy2"):
        monkeypatch.setattr(shutil, name, refuse(f"shutil.{name}"))
    yield attempts


def _run(host: FakeHost, name: str, arguments: dict[str, Any]) -> object:
    operation = find_operation(name)
    assert operation is not None
    return run_now(name, operation(host, arguments), arguments)


class TestDeletingKeepsTheOriginals:
    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("delete_clip", {}),
            ("delete_clip", {"ripple": True}),
            ("delete_clips", {}),
            ("delete_clips", {"ripple": True}),
        ],
    )
    def test_deleting_a_clip_keeps_the_file_and_the_pool_and_undo_restores_it(
        self,
        on_disk: FakeHost,
        original: Path,
        no_file_writes: list[str],
        name: str,
        arguments: dict[str, Any],
    ) -> None:
        # 壊れると、クリップを消しただけで素材のファイルか素材一覧の行まで消え、
        # 取り消してもクリップが戻らないか、戻っても絵が出ない
        before = on_disk.document.project
        content = original.read_bytes()
        stamp = original.stat().st_mtime_ns
        clip = before.timeline.tracks[0].clips[0]
        on_disk.select_clips([clip.id])

        _run(on_disk, name, {"clip_id": str(clip.id), **arguments})

        after = on_disk.document.project
        assert after.timeline.tracks[0].clips == ()
        assert after.media == before.media
        assert original.read_bytes() == content
        assert original.stat().st_mtime_ns == stamp
        assert no_file_writes == []

        on_disk.document.undo()
        assert on_disk.document.project == before

    def test_removing_media_keeps_the_file_and_undo_brings_the_row_back(
        self, on_disk: FakeHost, original: Path, no_file_writes: list[str]
    ) -> None:
        # 壊れると、AI が素材一覧から外しただけで素材のファイルが消えるか書き換わり、
        # 取り消しても素材一覧に戻らない（#349）
        before = on_disk.document.project
        content = original.read_bytes()
        clip = before.timeline.tracks[0].clips[0]
        _run(on_disk, "delete_clips", {"clip_ids": [str(clip.id)]})
        emptied = on_disk.document.project

        _run(on_disk, "remove_media", {"media_id": str(before.media[0].id)})

        assert on_disk.document.project.media == ()
        assert original.read_bytes() == content
        assert no_file_writes == []
        on_disk.document.undo()
        assert on_disk.document.project == emptied

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("remove_media", {}),
            ("remove_track", {}),
        ],
    )
    def test_containers_with_contents_are_refused(
        self, on_disk: FakeHost, no_file_writes: list[str], name: str, arguments: dict[str, Any]
    ) -> None:
        # 壊れると、AI が使っている素材を外して絵の出ないクリップを残すか、クリップの載った
        # トラックを中身ごと消し、消せる物がクリップを消す道具（#341）の外へ広がる
        before = on_disk.document.project
        ids = {
            "media_id": str(before.media[0].id),
            "track_id": str(before.timeline.tracks[0].id),
        }
        with pytest.raises(ToolError):
            _run(on_disk, name, {**ids, **arguments})
        assert on_disk.document.project == before
        assert no_file_writes == []

    def test_the_undo_tool_brings_a_deleted_clip_back_in_one_step(
        self, on_disk: FakeHost, no_file_writes: list[str]
    ) -> None:
        # 壊れると、AI が消したクリップを AI 自身が戻せない（戻すのに何段も要る）
        before = on_disk.document.project
        clip = before.timeline.tracks[0].clips[0]
        _run(on_disk, "split_clip", {"clip_id": str(clip.id), "frame": 90})
        middle = on_disk.document.project
        pieces = [piece.id for piece in middle.timeline.tracks[0].clips]
        _run(on_disk, "delete_clips", {"clip_ids": [str(piece) for piece in pieces]})

        _run(on_disk, "undo", {})
        assert on_disk.document.project == middle
        _run(on_disk, "undo", {})
        assert on_disk.document.project == before
        assert no_file_writes == []

    def test_the_guard_notices_a_write(self, original: Path, no_file_writes: list[str]) -> None:
        # 壊れると（見張りが効いていないと）、上の試験は書き込みがあっても通ってしまう
        with pytest.raises(PermissionError):
            original.write_bytes(b"x")
        with pytest.raises(PermissionError):
            original.unlink()
        assert len(no_file_writes) == 2
