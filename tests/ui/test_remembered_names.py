"""作品の外で覚えている名前を、AI へ送る結果で伏せる（#342 Codex の指摘）

本物の窓（MainWindow）で、AI に道具を使わせないまま字幕起こしの知らせを残し、別の作品を
開き直す 名前と場所を断った人の所で、どの読む道具の結果にも前の作品の名前が出ないことを見る
窓が開いたらその場で落とす
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import get_type_hints

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from sashimono.ai import host as host_module
from sashimono.ai.bridge import EditorBridge
from sashimono.ai.host import EditorHost
from sashimono.ai.operations import OPERATIONS
from sashimono.ai.outbound import ASKED, Outbound, SendChoice
from sashimono.asr.service import Job
from sashimono.core.commands import AddTrack
from sashimono.core.io.serialize import save_project
from sashimono.core.model import MediaItem, Track, TrackKind, Transcript
from sashimono.engine.package.archive import OpenedPackage
from sashimono.ui.main_window import MainWindow
from tests.ai.conftest import make_loaded
from tests.ai.test_bridge import call_in_thread
from tests.waiting import wait_until

MARK = "ZZSECRET"

#: 作品の外の物を AI へ返しうるホストの口 名前を覚える口（remembered_names）を通すと決めた物
#: 文字や辞書を返す口を EditorHost に足したら、ここへ足し、その口が返す名前を
#: remembered_names からも返す 足さないと下の試験が落ちる
TEXT_SOURCES = {
    "transcription_status",
    "start_transcription",
    # 話者の分離（#323） 始めた知らせに素材の名前が入る（今の作品の素材なので伏せ字の表にある）
    # 終わった知らせは transcription_status に並び、名前は _describe_job が覚える
    "start_speaker_separation",
    "app_settings",
    # 保存と書き出し（#327） 保存の知らせと書き出しの様子に、書いた場所・置き換える前の
    # ファイルを残した場所・控えの置き場が入る 書いた場所と残した場所は remembered_names から返す
    "write_project",
    "export_status",
    # 持ち出し用パッケージ（#423） 様子に書き出し先・開いたパッケージ・展開した作品の場所と、
    # 素材と書体の名前が入る 場所は remembered_names から返し、素材の名前は作品の物
    "package_status",
}
#: 本人の持ち物と設定（保存したプリセット・エイリアスと着せ方の設定 #308、音量の基準 #337、
#: ダッキングの下げ幅と速さ #329） 送る（使う道具は sends に Outbound.APP_SETTINGS を書く）
#: テンプレートの棚（#328）も本人の置き場の物 名前はアプリの設定として送り、フォルダの名前は
#: 名前と場所（一覧の folder の項目で伏せる） ファイルの場所は道具から返さない
#: 強調の動きの強さと長さの既定（#331）も本人の設定 縦動画への作り替えの既定（#334）も
#: 検査の直しの回数の上限（#339）も本人の設定で、
#: check_output が結果の fix_round に載せる（sends にアプリの設定を書いてある）
OWN_LIBRARY = {
    "fix_rounds",
    "saved_looks",
    "look_rules",
    "loudness_target",
    "duck_shape",
    "emphasis_style",
    # 演出のジャンルと強さ（#478） 使う道具は sends にアプリの設定を書く
    "direction_taste",
    # エクスプローラーの登録（#522） 登録したフォルダの場所は remembered_names からも返し、
    # 使う道具（search_library）は sends にアプリの設定と名前と場所を書く
    "material_library",
    "seam_style",
    # ナレーション（#335）のエンジンの場所と既定の声 使う道具は sends にアプリの設定を書く
    "narration_settings",
    # 静止画を置く長さ（#525） 本人の設定の秒をフレームへ直した数だけ 名前も場所も返さない
    "still_frames",
    # 色と雑音の自動補正の強さ・下げる量の既定（#336）
    "auto_color_strength",
    "denoise_reduction",
    "reframe_style",
    "template_shelf",
    # カスタムオブジェクトの名前（#349） 本人の置き場のスクリプト 道具はアプリの設定を送ると書く
    "custom_objects",
    # 互換性レポート（#352） 本人のアプリが覚えた記録 スクリプトの置き場の場所は一覧の
    # script_folders の項目で値ごと伏せ、失敗の文に混ざる場所は形で伏せる
    "compat_report",
    # 1 枚描き直した欄の Lua の記録（PR #649 の 32 回目） 互換性レポートの欄の Lua の行に替わる
    # 物で、同じ道具（get_compat_report）が同じ伏せ方で返す
    "field_lua_records",
    # AI に見せる絵の長い辺の上限（#344） 絵を返す道具が縮めた訳と断りの文に載せる
    "image_edge",
    # 画面の解析の部品が入っているか（#407） 本人の機械の様子 reframe が返事の faces に載せる
    "vision_ready",
    # 字幕の時刻のずらし・山をリミッターで抑えるか・書き出しのビットレートの決め方（#414）
    # check_output・normalize_loudness・export_video が問題の値と結果と確かめの箱に載せる
    "subtitle_timing",
    "loudness_limiter",
    "loudness_depth",
    "export_bitrate",
    # AI の字幕起こしのモデルと語の時刻（#469） transcribe が返事の method に載せる
    "ai_transcribe_model",
    "word_timestamps",
}
#: 作品の中身か、作品と書き出しの場所（伏せ字の表に直に入る）か、作品の外の名前を返す口そのもの
PROJECT_SIDE = {
    "document",
    "project",
    "active_scene",
    "set_active_scene",
    "playhead",
    "seek",
    "selected_clip",
    "select_clip",
    "selected_clips",
    "select_clips",
    "apply_commands",
    # コピー・切り取り・貼り付け（#349） 置き場はタイムラインの写しで、道具が返すのは
    # クリップの ID と長さだけ 素材の消えた写しは貼る所で断る（断る文に名前は無い）
    "clipboard",
    "set_clipboard",
    "insert_paste_all_tracks",
    # 開く・新規（#349） 何も返さない 開いた作品の場所は remembered_names からも返す
    "is_modified",
    "open_project_file",
    "start_new_project",
    # 持ち出し用パッケージ（#423） 何も返さない 様子は package_status が返し、待つ関数は真偽だけ
    "start_package_export",
    "start_package_open",
    "package_waiter",
    # スクリプトを読み直す（本数だけ返す）・配置のテンプレート（命令だけ返す #349）
    "reload_scripts",
    "alignment_commands",
    # OS のクリップボードへ置く（#349） 返すのは描いたフレームだけ
    "copy_snapshot_image",
    "copy_text",
    # 取り消しとやり直し（#333） 作品の履歴を辿るだけで、何も返さない
    "undo",
    "redo",
    "stop_playback",
    # 人が見ている表示（#352） 返すのはフレーム・ID・進み具合の数だけで、名前と場所は持たない
    "view_state",
    "render_png",
    # コマを並べた絵（#320） 描くのは作品の中身だけ 送る道具は sends に絵を書く
    "start_sheet",
    # 場面の説明（#326） 描くのは作品の素材の絵だけ 覚えるのは AI が書いた説明の文と素材の秒で、
    # 素材の名前と場所は持たない（鍵はハッシュ） 説明を返す search_media は sends に字幕と文字を書く
    "start_media_sheet",
    "scene_notes",
    "remember_scene_notes",
    # 音量の推移のグラフ（#338） 描くのは道具が渡した時刻と値だけ 送る道具は sends に絵を書く
    "draw_sound_graph",
    "probe",
    "splits_media",
    # 詰めるときの本人の設定（#413） 返すのは真偽だけ
    "ripple_follows_layers",
    # 欄の Lua を許すか（#594） 返すのは真偽と、決まった断りの文だけ
    "allows_field_lua",
    "field_lua_refusal",
    # 起こしの様子（#413） 返すのは真偽と待つ関数だけで、名前は transcription_status の知らせに出る
    "transcribing",
    "transcription_waiter",
    "subtitle_wrap_share",
    "analyze",
    "waveform",
    # 色を測るサムネイル（#336） 素材の絵の縮めた物 道具は測った数だけを返し、絵は送らない
    "filmstrip",
    "request_scenes",
    "scene_state",
    "scene_waiter",
    # 画面の中身（#324） 調べるのは作品の素材の絵だけで、作品の外の名前を覚えない
    # 読めた文字を返す道具は sends に字幕と文字を書く
    "request_screen",
    "screen_state",
    "screen_waiter",
    # 仕上がりの検査（#337） 調べるのは作品か、作品と書き出しのフォルダの中の動画だけ
    "request_check",
    "check_state",
    "check_waiter",
    "project_path",
    "export_folder",
    "remembered_names",
    # 保存と書き出し（#327） 書く先は作品と書き出しのフォルダの中だけ 返すのは書いた場所・
    # コマ・止められたか・待つ関数で、書いた場所は remembered_names からも返す
    "write_subtitles",
    "write_snapshot",
    # ナレーション（#335） 書くのは作品のフォルダの narration だけ 返すのはそのフォルダの場所
    # （作品の場所の下なので伏せ字の表に直に入る）で、書いた場所は remembered_names からも返す
    "make_narration_folder",
    "write_narration",
    # 静止画を素材にする（#525） 書くのは作品のフォルダの stills だけ 返すのはそのフォルダの場所
    "make_still_folder",
    "start_export",
    "export_waiter",
    "cancel_export",
}


@pytest.fixture(autouse=True)
def no_popups(monkeypatch: pytest.MonkeyPatch) -> None:
    """窓が開いたらその場で落とす 作品を開く窓は試験の中で差し替える"""

    def popped(*_args: object, **_kwargs: object) -> object:
        pytest.fail("試験の途中で窓が開いた")

    for name in ("question", "warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, name, popped)
    monkeypatch.setattr(QDialog, "exec", popped)
    monkeypatch.setattr(QMessageBox, "exec", popped)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", popped)


@pytest.fixture
def window(
    qt_application: QApplication,
    video_media: MediaItem,
    transcript: Transcript,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[MainWindow]:
    """目印の名前の作品で字幕起こしの知らせを残し、AI に道具を使わせないまま別の作品を開いた窓"""
    del qt_application
    media = replace(video_media, path=Path(f"C:/Users/{MARK}人/{MARK}素材.mp4"))
    marked = replace(make_loaded(media, transcript), name=f"{MARK}作品")
    created = MainWindow(marked, confirm_unsaved=False)
    created._path = tmp_path / f"{MARK}作品.sme"
    # 起こしが終わったときと同じ道で知らせを書く（poll_transcription の中と同じ 2 行）
    panel = created._subtitles
    name = panel._describe_job(Job(media.id, media.path))
    panel._job_notes.append(f"{name}: 終了した")
    other = tmp_path / "ふつう.sme"
    save_project(replace(make_loaded(video_media, transcript), name="ふつう"), other)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args, **_kwargs: (str(other), ""))
    created.open_project()
    assert created.project_path == other
    yield created
    created._chat.close_session()
    created.close()
    created.deleteLater()


def _call(window: MainWindow, name: str) -> str:
    bridge: EditorBridge = window._chat._bridge
    bridge.set_send_choices(
        dict.fromkeys(ASKED, SendChoice.ALLOW) | {Outbound.FILES: SendChoice.DENY}
    )
    operation = next(op for op in OPERATIONS if op.name == name)
    done, box = call_in_thread(bridge, operation, {})
    # 返る時間は機械の速さで変わる 秒で区切らず、道具が返るのを待つ（#405）
    wait_until(done.is_set, "道具", step=window._chat._poll)
    return json.dumps(
        {"result": box.get("result"), "error": str(box.get("error") or "")},
        ensure_ascii=False,
        default=str,
    )


class TestAfterOpeningAnotherProject:
    def test_the_old_names_are_still_in_the_records(self, window: MainWindow) -> None:
        # 前提が崩れると下の試験が何も見ていないことになる 知らせには前の素材の名前が残る
        assert MARK in window.transcription_status()

    @pytest.mark.parametrize(
        "name",
        # 絵は描かない（名前は混ざらず、本物の窓で描くと遅い）
        [op.name for op in OPERATIONS if not (op.writes or op.asks or op.name == "preview_frame")],
    )
    def test_reading_tools_do_not_send_the_old_names(self, window: MainWindow, name: str) -> None:
        # 壊れると、AI に道具を使わせないまま別の作品を開いた人の所で、前の作品の素材の名前
        # （ユーザー名入りの場所も）が、字幕起こしの知らせに混ざって外へ出る
        assert MARK not in _call(window, name)

    def test_the_host_returns_what_it_remembers(self, window: MainWindow) -> None:
        # 壊れると、作品の外で覚えている名前の口が空のまま、伏せ字の表へ何も渡らない
        remembered = window.remembered_names()
        assert any(MARK in value for value in remembered)


class TestAnUnopenedPackage:
    def test_the_unpacked_folder_is_not_sent(self, window: MainWindow, tmp_path: Path) -> None:
        # 壊れると、展開した後に開かなかったパッケージ（展開の間に編集した など）の展開先が
        # 様子の文に残り、名前と場所を送らないと決めた人の所でもユーザー名ごと外へ出る
        folder = tmp_path / f"{MARK}展開"
        opened = OpenedPackage(
            project_path=folder / "作品.sme",
            project=window.document.project,
            folder=folder,
            fonts=(),
            scripts=(),
            made_by="",
        )
        window._package._by_assistant = True
        window.document.execute(AddTrack(Track(TrackKind.AUDIO, "未保存の変更")))
        window._package_ended("open", opened)
        assert MARK in str(window.package_status()["message"])
        assert MARK not in _call(window, "package_status")


class TestEveryTextSourceGoesThroughThePort:
    def test_the_list_of_text_sources_matches_the_host(self) -> None:
        # 壊れると、作品の外の物を返す口を EditorHost に足した人が、その口の名前を
        # remembered_names から返すのを忘れ、別の作品を開いた後に伏せずに送る
        hints = {
            name: hint
            for name, value in vars(EditorHost).items()
            if callable(value) and not name.startswith("_")
            for hint in [get_type_hints(value, vars(host_module)).get("return")]
        }
        texts = {name for name, hint in hints.items() if hint in (str, dict[str, object])}
        assert texts == TEXT_SOURCES
        assert "remembered_names" in hints

    def test_every_port_of_the_host_is_sorted(self) -> None:
        # 壊れると、作品の外の物（本人の持ち物の名前・置き場など）を返す口を足した人が、
        # 送り方を決めないまま道具から返し、名前と場所を断った人の所でも伏せずに送る
        # 口を足したら、下の 3 つのどれかに入れる 作品の外の名前を返すなら TEXT_SOURCES に入れて
        # remembered_names からも返す 本人の持ち物なら OWN_LIBRARY に入れ、使う道具の sends に
        # アプリの設定（Outbound.APP_SETTINGS）を書く
        ports = {name for name in vars(EditorHost) if not name.startswith("_")}
        sorted_ports = [TEXT_SOURCES, OWN_LIBRARY, PROJECT_SIDE]
        assert set().union(*sorted_ports) == ports
        assert sum(len(group) for group in sorted_ports) == len(ports)

    def test_tools_that_read_the_own_library_declare_app_settings(self) -> None:
        # 壊れると、プリセットやエイリアスの名前を断りの文に並べる道具が、送る物にそれを書かず、
        # 設定画面と個人情報の扱いの一覧に無い物が外へ出る
        for name in (
            "place_subtitles",
            "check_output",
            "list_looks",
            "apply_preset",
            "place_alias",
            "place_template",
            "apply_template",
            # 強調の動き（#331） 結果に本人の設定の強さ・長さ・動き方の既定が載る
            "emphasize",
            # つなぎ目（#332） 結果に本人の設定の処理の種類と長さの既定が載る
            "smooth_cuts",
            "jet_cut",
            # ナレーション（#335） 結果と断りの文に本人の設定のエンジンの場所と既定の声が載る
            "list_voices",
            "generate_narration",
            # 色と雑音の自動補正（#336） 結果に本人の設定の強さと下げる量の既定が載る
            "auto_color",
            "reduce_noise",
            # カスタムオブジェクト（#349） 一覧と、無い名前の断りに置き場のスクリプトの名前が載る
            "list_custom_objects",
            "add_custom_object",
            # 互換性レポート（#352） 本人のアプリの記録を返す
            "get_compat_report",
            # エクスプローラー（#522） 結果に本人の設定の使ってよい分類と BGM の可否が載る
            "search_library",
            # 縦動画への作り替え（#334） 結果に本人の設定の大きさ・枠の動かし方・ならす長さが載る
            "reframe",
            # 絵の長い辺の上限（#344） 縮めた訳と断りの文に本人の設定の画素が載る
            "preview_frame",
            "contact_sheet",
            "preview_range",
            # 書き出しの既定のビットレート（#414） 本人の設定と素材から決めた値が確かめの箱に載る
            "export_video",
            "normalize_loudness",
        ):
            operation = next(op for op in OPERATIONS if op.name == name)
            assert Outbound.APP_SETTINGS in operation.sends, name
