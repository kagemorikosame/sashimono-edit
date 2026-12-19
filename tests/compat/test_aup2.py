"""AviUtl2 のプロジェクト（``.aup2``）を読む（#460）

見本はどれも手で組んだ小さな文字列 形は AviUtl2 v2.1.6a に保存させた物
（``tools/aup2_probes.py``）から写した 実物のファイルはリポジトリに入れない（配布物を
入れない決まり） 実機での一括の確かめは道具で行い、件数は PR に書く
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path, PureWindowsPath

import pytest

from sashimono.compat.aviutl import aup2 as aup2_module
from sashimono.compat.aviutl import catalog as catalog_module
from sashimono.compat.aviutl.aup2 import (
    Aup2Project,
    aviutl2_folders,
    installed_aviutl2,
    load_aup2,
    parse_aup2,
    resolve_variables,
)
from sashimono.compat.aviutl.catalog import ScriptCatalog
from sashimono.compat.aviutl.exo import ExoParseError
from sashimono.compat.aviutl.mapping import map_object
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.looks import aup2_commands, aviutl_file_commands, aviutl_file_media
from sashimono.core.commands import AddTrack, Command
from sashimono.core.model import (
    AudioStreamInfo,
    LayerMode,
    MediaItem,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
    VideoStreamInfo,
)
from sashimono.core.timebase import FrameRate

RATE = FrameRate(30)
MOVIE = r"D:\録画\試し.mp4"

#: AviUtl2 が書く頭 シーンの欄は表示の物を省いた（読み手は見ない）
HEAD = """[project]
version=2010601
file=C:\\作品\\試し.aup2
display.scene=0
preview.scene=0
[scene.0]
scene=0
name=Root
video.width=640
video.height=360
video.rate=30
video.scale=1
audio.rate=44100
"""

TEXT = """effect.name=テキスト
サイズ=40.00
文字色=ffffff
影・縁色=000000
文字装飾=標準文字
文字揃え=左寄せ[上]
テキスト={text}
"""

DRAW = """effect.name=標準描画
X={x}
Y=0.00
Z=0.00
拡大率=100.000
縦横比=0.000
透明度=0.00
合成モード=通常
"""

#: 動画ファイル と、その置き方の 映像再生（標準描画 に 音量 と 左右 が足された物）
MOVIE_OBJECT = """[{index}]
layer={layer}
frame=0,59
[{index}.0]
effect.name=動画ファイル
再生位置=0.000,0.000,再生範囲,0
再生速度=100.00
ファイル={path}
トラック=0
ループ再生=0
音声付き={with_sound}
[{index}.1]
effect.name=映像再生
X=120.00
Y=0.00
Z=0.00
拡大率=100.000
縦横比=0.000
透明度=0.00
合成モード=通常
音量=50.00
左右=0.00
"""


def text_object(index: int, *, layer: int = 0, scene: int | None = None, text: str = "字") -> str:
    owner = f"scene={scene}\n" if scene is not None else ""
    return (
        f"[{index}]\nlayer={layer}\n{owner}frame=0,29\n"
        f"[{index}.0]\n{TEXT.format(text=text)}[{index}.1]\n{DRAW.format(x='0.00')}"
    )


def scene_head(number: int, *, name: str = "子", rate: int = 30) -> str:
    return (
        f"[scene.{number}]\nscene={number}\nname={name}\nvideo.width=320\nvideo.height=180\n"
        f"video.rate={rate}\nvideo.scale=1\naudio.rate=44100\n"
    )


def apply(project: Project, commands: list[Command]) -> Project:
    for command in commands:
        project = command.apply(project)
    return project


def movie_item(path: Path) -> MediaItem:
    return MediaItem(
        path=path,
        duration=Fraction(4),
        video_streams=(
            VideoStreamInfo(
                index=0,
                width=64,
                height=64,
                frame_rate=RATE,
                time_base=Fraction(1, 30),
                codec="h264",
                pixel_format="yuv420p",
            ),
        ),
        audio_streams=(
            AudioStreamInfo(
                index=1, sample_rate=48000, channels=2, time_base=Fraction(1, 48000), codec="aac"
            ),
        ),
    )


def project_with(mode: str = LayerMode.SEPARATED) -> Project:
    return Project.create(ProjectSettings(width=640, height=360, frame_rate=RATE, layer_mode=mode))


def place(text: str, project: Project, tmp_path: Path, **kwargs: object) -> Project:
    source = tmp_path / "試し.aup2"
    source.write_text(text, encoding="utf-8")
    probe = kwargs.get("probe", lambda _path: None)
    _found, commands = aup2_commands(
        load_aup2(source),
        source,
        project,
        probe,  # type: ignore[arg-type]
        report=CompatibilityReport(),
    )
    return apply(project, commands)


class TestParse:
    def test_layers_are_counted_from_one(self) -> None:
        # .aup2 は 0 始まり 揃えないと、レイヤー 1 の物が 2 本目のトラックへずれる
        document = parse_aup2(HEAD + text_object(0, layer=0) + text_object(1, layer=2))
        assert [obj.layer for obj in document.root.objects] == [1, 3]

    def test_the_scene_key_decides_the_owner(self) -> None:
        # AviUtl2 は [scene.1] の後ろに書いただけの物をルートへ置いた 持ち主は scene= で決まる
        text = (
            HEAD
            + scene_head(1)
            + text_object(0, text="ルート")
            + text_object(1, scene=1, text="子の中")
        )
        document = parse_aup2(text)
        assert [scene.number for scene in document.scenes] == [0, 1]
        child = document.scene(1)
        assert child is not None
        assert child.name == "子"
        assert len(document.root.objects) == 1
        assert len(child.objects) == 1
        content = child.objects[0].content
        assert content is not None
        assert content.text() == "子の中"

    def test_layer_settings_are_read(self) -> None:
        # [layer.N] の N は通し番号 どのレイヤーかは layer= が決める
        text = HEAD + "[layer.0]\nlayer=2\nname=下書き\nhide=1\nlock=1\n" + text_object(0)
        (setting,) = parse_aup2(text).root.layers
        assert (setting.layer, setting.name, setting.hidden, setting.locked) == (
            3,
            "下書き",
            True,
            True,
        )

    def test_a_file_without_the_project_section_is_refused(self) -> None:
        # .exo や .object を .aup2 として読むと、レイヤーの数え方が 1 つずれる
        with pytest.raises(ExoParseError):
            parse_aup2("[0]\nlayer=1\nframe=0,9\n[0.0]\neffect.name=テキスト\n")

    def test_odd_section_numbers_are_skipped(self) -> None:
        # int へそのまま渡すと、² や 4300 桁を越える番号で ValueError が読み込みの外へ漏れ、
        # 画面の「読み込めない」の窓を通らずに落ちる（PR #590 の Sourcery の指摘）
        text = HEAD + "[²]\nlayer=0\n[" + "9" * 5000 + "]\nlayer=0\n" + text_object(0)
        assert len(parse_aup2(text).root.objects) == 1

    def test_a_huge_layer_number_is_refused(self) -> None:
        # 置く側はその番号までトラックを作る 断らないと 1 行で読み込みが止まる
        with pytest.raises(ExoParseError, match="レイヤーの番号"):
            parse_aup2(HEAD + text_object(0, layer=1_000_000))
        with pytest.raises(ExoParseError, match="レイヤーの番号"):
            parse_aup2(HEAD + "[layer.0]\nlayer=1000000\nhide=1\n")

    def test_load_names_the_file_in_the_error(self, tmp_path: Path) -> None:
        # 名前が無いと、どの .aup2 が読めなかったのかを窓の文から追えない
        broken = tmp_path / "壊れた.aup2"
        broken.write_text("[0]\nlayer=0\n", encoding="utf-8")
        with pytest.raises(ExoParseError, match=r"壊れた\.aup2"):
            load_aup2(broken)


class TestVariables:
    def _image(self, path: str) -> Aup2Project:
        return parse_aup2(
            HEAD
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=画像ファイル\n"
            + f"ファイル={path}\n[0.1]\n{DRAW.format(x='0.00')}"
        )

    def _file_of(self, document: Aup2Project) -> str:
        content = document.root.objects[0].content
        assert content is not None
        return content.params["ファイル"]

    @pytest.mark.parametrize(
        ("written", "expected"),
        [
            # AviUtl2 は変数を置き場へ置き換え、後ろの文字をそのままつないだ
            (r"%Figure%\星.png", r"C:\ProgramData\aviutl2\Figure\星.png"),
            (r"%AppData%\a.png", r"C:\ProgramData\aviutl2\a.png"),
            (r"%Script%\b.png", r"C:\ProgramData\aviutl2\Script\b.png"),
        ],
    )
    def test_folder_variables_are_resolved(self, written: str, expected: str) -> None:
        # 解かないと %Figure% のまま素材を探し、置き場にある絵が見つからない扱いになる
        folders = aviutl2_folders({"PROGRAMDATA": r"C:\ProgramData"})
        resolved = resolve_variables(self._image(written), folders)
        # 書かれた場所は Windows の形 ホストの区切りで比べると、Windows 以外で \\ を区切りと見ない
        assert PureWindowsPath(self._file_of(resolved)) == PureWindowsPath(expected)

    def test_names_are_case_sensitive(self) -> None:
        # AviUtl2 は %figure% を解かずに残した 同じに読むと、元で見つからない物を結んでしまう
        report = CompatibilityReport()
        folders = aviutl2_folders({"PROGRAMDATA": r"C:\ProgramData"})
        resolved = resolve_variables(self._image(r"%figure%\星.png"), folders, report)
        assert self._file_of(resolved) == r"%figure%\星.png"
        assert report.missing["AviUtl2 の場所の変数: %figure%"] == 1

    def test_the_install_folder_needs_the_install(self, tmp_path: Path) -> None:
        # 本体の場所はこちらから分からない 分からなければ残して数える（黙って落とさない）
        report = CompatibilityReport()
        folders = aviutl2_folders({"PROGRAMDATA": r"C:\ProgramData"})
        resolve_variables(self._image(r"%AppInstall%\a.png"), folders, report)
        assert report.missing["AviUtl2 の場所の変数: %AppInstall%"] == 1
        with_install = aviutl2_folders({}, install=tmp_path)
        resolved = resolve_variables(self._image(r"%AppInstall%\a.png"), with_install)
        assert PureWindowsPath(self._file_of(resolved)) == PureWindowsPath(tmp_path / "a.png")

    def test_the_install_is_found_from_the_environment(self, tmp_path: Path) -> None:
        # 本体の隣に data を置く使い方では、本体の場所が分からないと置き場を取り違える
        exe = tmp_path / "aviutl2.exe"
        exe.write_bytes(b"")
        assert installed_aviutl2({"AVIUTL2_EXE": str(exe)}) == tmp_path
        assert installed_aviutl2({"AVIUTL2_EXE": str(tmp_path / "無い.exe")}) is None

    def test_a_data_folder_beside_the_install_wins(self, tmp_path: Path) -> None:
        # 本体の隣の data があれば、そこが設定の置き場（AviUtl2 の決まり）
        (tmp_path / "data").mkdir()
        folders = aviutl2_folders({"PROGRAMDATA": r"C:\ProgramData"}, install=tmp_path)
        assert folders["Figure"] == tmp_path / "data" / "Figure"


class TestPlaybackDraw:
    def test_the_movie_placement_is_read(self) -> None:
        # 映像再生 を読まないと、動画ファイルの位置と大きさがどれも既定へ戻る
        document = parse_aup2(
            HEAD + MOVIE_OBJECT.format(index=0, layer=0, path=MOVIE, with_sound=0)
        )
        report = CompatibilityReport()
        mapped = map_object(document.root.objects[0], RATE, report=report)
        assert mapped is not None
        (transform,) = [effect for effect in mapped.clip.effects if effect.kind == "transform"]
        assert float(transform.params["pos_x"].at(0)) == 120.0  # type: ignore[union-attr]
        assert not mapped.with_sound
        assert "フィルタ: 映像再生" not in report.missing

    def test_a_movie_with_sound_carries_its_volume(self) -> None:
        # 音声付き の動画は自分の音を鳴らす 映像再生 の 音量 はその音に掛かる
        document = parse_aup2(
            HEAD + MOVIE_OBJECT.format(index=0, layer=0, path=MOVIE, with_sound=1)
        )
        report = CompatibilityReport()
        mapped = map_object(document.root.objects[0], RATE, report=report)
        assert mapped is not None
        assert mapped.with_sound
        (volume,) = mapped.audio_effects
        assert volume.kind == "audio_volume"
        assert volume.fixed
        assert float(volume.params["volume"].at(0)) == 50.0  # type: ignore[union-attr]
        assert not report.missing

    def test_split_layers_place_a_linked_sound(self, tmp_path: Path) -> None:
        # 分ける方式では絵と音をリンクした 2 本にする 絵だけを置くと録画の音が消える
        movie = tmp_path / "録画.mp4"
        movie.write_bytes(b"")
        item = movie_item(movie)
        project = place(
            HEAD + MOVIE_OBJECT.format(index=0, layer=0, path=movie, with_sound=1),
            project_with(),
            tmp_path,
            probe=lambda _path: item,
        )
        tracks = project.timeline.tracks
        picture = [c for t in tracks if t.kind is TrackKind.VIDEO for c in t.clips]
        sound = [c for t in tracks if t.kind is TrackKind.AUDIO for c in t.clips]
        assert len(picture) == len(sound) == 1
        assert picture[0].link_group is not None
        assert picture[0].link_group == sound[0].link_group
        assert sound[0].stream_index == 1
        assert any(effect.kind == "audio_volume" for effect in sound[0].effects)

    def test_mixed_layers_keep_one_clip_with_sound(self, tmp_path: Path) -> None:
        # 混合の方式では 1 本で絵と音を持つ 音を持たせないと、録画を並べた作品が無音になる
        movie = tmp_path / "録画.mp4"
        movie.write_bytes(b"")
        item = movie_item(movie)
        project = place(
            HEAD + MOVIE_OBJECT.format(index=0, layer=0, path=movie, with_sound=1),
            project_with(LayerMode.MIXED),
            tmp_path,
            probe=lambda _path: item,
        )
        (clip,) = [c for t in project.timeline.tracks for c in t.clips]
        assert clip.audio_stream == 1
        assert clip.show_picture


class TestScenes:
    def test_a_scene_object_shows_the_imported_scene(self, tmp_path: Path) -> None:
        # シーン オブジェクトが何も指さないと、中身の無い枠だけが残る
        text = (
            HEAD
            + scene_head(1, name="子シーン")
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=シーン\n"
            + "再生位置=0.000,0.000,再生範囲,0\n再生速度=100.00\nシーン=1\nループ再生=0\n"
            + f"[0.1]\n{DRAW.format(x='0.00')}"
            + text_object(1, scene=1, text="中")
        )
        project = place(text, project_with(), tmp_path)
        (scene,) = project.scenes
        assert scene.name == "子シーン"
        (inner,) = [c for t in scene.timeline.tracks for c in t.clips]
        assert inner.source is not None
        assert inner.source.params["text"] == "中"
        (outer,) = [c for t in project.timeline.tracks for c in t.clips]
        assert outer.scene_id == scene.id

    def test_an_unused_empty_scene_is_not_added(self, tmp_path: Path) -> None:
        # AviUtl2 は空のシーンも書く 足すと使わないシーンが一覧に増える
        project = place(HEAD + scene_head(1) + text_object(0), project_with(), tmp_path)
        assert project.scenes == ()

    def test_an_object_shorter_than_a_frame_after_retiming_is_left_out(
        self, tmp_path: Path
    ) -> None:
        # 60fps の 1 フレームは 30fps で 1 フレームに満たない 広げると隣と重なり、置くときに
        # 断られて読み込みごと失敗する（PR #590 の CodeRabbit の指摘）
        def one_frame(index: int, frame: int) -> str:
            return (
                f"[{index}]\nlayer=0\nscene=1\nframe={frame},{frame}\n"
                f"[{index}.0]\n{TEXT.format(text='中')}[{index}.1]\n{DRAW.format(x='0.00')}"
            )

        text = (
            HEAD
            + scene_head(1, rate=60)
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=シーン\nシーン=1\n"
            + one_frame(1, 0)
            + one_frame(2, 1)
            + one_frame(3, 2)
            + one_frame(4, 3)
        )
        project = place(text, project_with(), tmp_path)
        inner = sorted(c.timeline_start for t in project.scenes[0].timeline.tracks for c in t.clips)
        assert inner == [0, 1]

    def test_midpoints_that_meet_after_retiming_are_moved_apart(self, tmp_path: Path) -> None:
        # 中間点が頭と同じフレームへ丸まると、写す側が点を断って動きを先頭の値で止め、終わりの
        # 100 まで消える 1 フレームずらして全部の値を残す（PR #590 の CodeRabbit の指摘）
        text = (
            HEAD
            + scene_head(1, rate=60)
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=シーン\nシーン=1\n"
            + "[1]\nlayer=0\nscene=1\nframe=0,1,59\n"
            + f"[1.0]\n{TEXT.format(text='中')}"
            + "[1.1]\neffect.name=標準描画\nX=0.00,50.00,100.00,直線移動,0\nY=0.00\n"
        )
        project = place(text, project_with(), tmp_path)
        (inner,) = [c for t in project.scenes[0].timeline.tracks for c in t.clips]
        (transform,) = [e for e in inner.effects if e.kind == "transform"]
        moving = transform.params["pos_x"]
        assert float(moving.at(0)) == 0.0  # type: ignore[union-attr]
        assert float(moving.at(29)) == 100.0  # type: ignore[union-attr]

    def test_a_scene_at_another_rate_keeps_its_seconds(self, tmp_path: Path) -> None:
        # こちらのシーンは作品のレートに揃える 数え直さないと 60fps のシーンが倍の長さになる
        text = (
            HEAD
            + scene_head(1, rate=60)
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=シーン\nシーン=1\n"
            + f"[0.1]\n{DRAW.format(x='0.00')}"
            + "[1]\nlayer=0\nscene=1\nframe=60,119\n"
            + f"[1.0]\n{TEXT.format(text='中')}[1.1]\n{DRAW.format(x='0.00')}"
        )
        project = place(text, project_with(), tmp_path)
        (inner,) = [c for t in project.scenes[0].timeline.tracks for c in t.clips]
        assert (inner.timeline_start, inner.duration) == (30, 30)

    def test_retiming_converts_the_move_but_keeps_the_words(self, tmp_path: Path) -> None:
        # 60fps のシーンの反復移動 ``|30`` は 0.5 秒で端へ着く 30fps の作品では 15 フレーム
        # 本文が同じ形でも字幕は書き換えない（PR #590 の CodeRabbit の指摘）
        line = "-300,300,反復移動,0|30"
        text = (
            HEAD
            + scene_head(1, rate=60)
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=シーン\nシーン=1\n"
            + f"[0.1]\n{DRAW.format(x='0.00')}"
            + "[1]\nlayer=0\nscene=1\nframe=0,119\n"
            + f"[1.0]\n{TEXT.format(text=line)}[1.1]\n{DRAW.format(x=line)}"
        )
        project = place(text, project_with(), tmp_path)
        (inner,) = [c for t in project.scenes[0].timeline.tracks for c in t.clips]
        assert inner.source is not None
        assert inner.source.params["text"] == line
        (transform,) = [e for e in inner.effects if e.kind == "transform"]
        moving = transform.params["pos_x"]
        assert float(moving.at(15)) == pytest.approx(300.0)  # type: ignore[union-attr]
        assert float(moving.at(30)) == pytest.approx(-300.0)  # type: ignore[union-attr]


NOT_COPIED = "（今あるトラックへ置いたので写さない）"


class TestLayers:
    def test_settings_for_an_existing_track_are_counted(self, tmp_path: Path) -> None:
        # 本人のトラックの状態は変えないが、写さなかった名前やロックは数える 黙って落とさない
        project = apply(project_with(), [AddTrack(Track(TrackKind.VIDEO, "V1"))])
        source = tmp_path / "試し.aup2"
        layer = "[layer.0]\nlayer=0\nname=下書き\nlock=1\n"
        source.write_text(HEAD + layer + text_object(0), encoding="utf-8")
        report = CompatibilityReport()
        _found, commands = aup2_commands(
            load_aup2(source), source, project, lambda _p: None, report=report
        )
        placed = apply(project, commands)
        assert placed.timeline.tracks[0].name == "V1"
        assert report.missing[f"AviUtl2 のレイヤーの名前{NOT_COPIED}"] == 1
        assert report.missing[f"AviUtl2 のレイヤーのロック{NOT_COPIED}"] == 1

    def test_a_sound_only_layer_does_not_name_an_empty_video_track(self, tmp_path: Path) -> None:
        # 映像トラックは番号の間も埋めて作る 音だけのレイヤーの名前を空の映像トラックへ付けると、
        # 音の側で落とした設定に気付けない（PR #590 の CodeRabbit の指摘）
        sound = tmp_path / "声.wav"
        sound.write_bytes(b"")
        item = MediaItem(
            path=sound,
            duration=Fraction(4),
            audio_streams=(
                AudioStreamInfo(
                    index=0,
                    sample_rate=48000,
                    channels=2,
                    time_base=Fraction(1, 48000),
                    codec="pcm",
                ),
            ),
        )
        text = (
            HEAD
            + "[layer.0]\nlayer=0\nname=声\nlock=1\n"
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=音声ファイル\n"
            + f"ファイル={sound}\n[0.1]\neffect.name=音声再生\n音量=100.00\n"
            + text_object(1, layer=1)
        )
        source = tmp_path / "試し.aup2"
        source.write_text(text, encoding="utf-8")
        report = CompatibilityReport()
        project = project_with()
        _found, commands = aup2_commands(
            load_aup2(source), source, project, lambda _p: item, report=report
        )
        placed = apply(project, commands)
        videos = [t for t in placed.timeline.tracks if t.kind is TrackKind.VIDEO]
        assert all(t.name != "声" and not t.locked for t in videos)
        assert report.missing["AviUtl2 のレイヤーの名前（音声トラックは分け合うので写さない）"] == 1

    def test_a_hidden_layer_is_muted(self, tmp_path: Path) -> None:
        # 作者が隠していた下書きが表へ出ないよう、作ったトラックをミュートにする
        text = HEAD + "[layer.0]\nlayer=1\nname=下書き\nhide=1\n" + text_object(0, layer=1)
        project = place(text, project_with(), tmp_path)
        track = next(t for t in project.timeline.tracks if t.clips)
        assert track.muted
        assert track.name == "下書き"


class TestChoices:
    def test_the_default_gradient_mix_is_not_reported(self) -> None:
        # 既定の RGB まで記録すると、写せている物が穴の一覧の上位を埋める
        def gradient(mix: str) -> CompatibilityReport:
            text = (
                HEAD
                + text_object(0)
                + "[0.2]\neffect.name=グラデーション\n強さ=100.0\n形状=線形\n"
                + f"色補間={mix}\n開始色=ffffff\n終了色=000000\n"
            )
            report = CompatibilityReport()
            map_object(parse_aup2(text).root.objects[0], RATE, report=report)
            return report

        assert "グラデーションの項目: 色補間" not in gradient("RGB").missing
        assert gradient("HSV").missing["グラデーションの項目: 色補間"] == 1


class TestMeasuredItems:
    """AviUtl2 v2.1.6a に描かせて測った項目（#460 の 5 回目 ``aviutl_filter_probes.py --fifth``）"""

    def _report(self, content: str, block: str) -> tuple[object, CompatibilityReport]:
        report = CompatibilityReport()
        text = HEAD + f"[0]\nlayer=0\nframe=0,29\n[0.0]\n{content}[0.1]\n{block}"
        mapped = map_object(parse_aup2(text).root.objects[0], RATE, report=report)
        assert mapped is not None
        return mapped, report

    def test_the_colour_correction_switches_change_nothing(self) -> None:
        # 飽和する と 色空間 は値を変えても AviUtl2 の絵が 1 画素も変わらなかった 数えると、
        # 写せている色調補正が穴の一覧に並ぶ
        _, report = self._report(
            TEXT.format(text="字"),
            "effect.name=色調補正\n明るさ=180.00\n飽和する=0\n色空間=RGB\n",
        )
        assert not report.missing

    def test_a_mask_keeps_its_size_as_the_circle(self) -> None:
        # マスクの サイズ は円の直径（100 で直径 98） 読まないとマスクが掛からず四角のまま出る
        mapped, report = self._report(
            TEXT.format(text="字"),
            "effect.name=マスク\nX=0.0\nY=0.0\nサイズ=200\n縦横比=0.00\nマスクの種類=円\n",
        )
        (mask,) = [e for e in mapped.clip.effects if e.kind == "mask"]  # type: ignore[attr-defined]
        assert mask.params["shape"] == "ellipse"
        assert float(mask.params["mask_width"].at(0)) == 200.0
        assert float(mask.params["mask_height"].at(0)) == 200.0
        assert not report.missing


class TestSceneChanges:
    def _mapped(self, body: str) -> tuple[str | None, CompatibilityReport]:
        report = CompatibilityReport()
        text = HEAD + "[0]\nlayer=0\nframe=0,29\n[0.0]\n" + body
        mapped = map_object(parse_aup2(text).root.objects[0], RATE, report=report)
        assert mapped is not None
        source = mapped.clip.source
        return (str(source.params["style"]) if source is not None else None), report

    def test_the_built_in_kind_is_read(self) -> None:
        # AviUtl2 は組み込みの切り替え方を 種類 に書く 読まないと真ん中で入れ替わるだけになる
        style, report = self._mapped("effect.name=シーンチェンジ\n種類=クロスフェード\n反転=0\n")
        assert style == "fade"
        assert not report.missing

    def test_a_script_scene_change_stays_a_transition(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本体のスクリプトの切り替えは中身の名前に書かれる 知らない物として捨てると場面が変わらない
        # 本体の台本を読まない設定では、真ん中で入れ替えて理由を添えて数える（#593）
        monkeypatch.setattr(catalog_module, "_builtin_enabled", False)
        monkeypatch.setattr(catalog_module, "_catalog", ScriptCatalog(roots=()))
        style, report = self._mapped("effect.name=発光(シーンチェンジ)\n明るさ=33.0\n")
        assert style == "switch"
        assert "オブジェクト: 発光(シーンチェンジ)" not in report.missing
        line = "シーンチェンジ: 発光(シーンチェンジ)（本体の台本を読まない設定）"
        assert report.missing[line] == 1

    def test_an_unknown_install_is_named_as_the_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本体が見つからないなら、設定画面で本体のフォルダを選べば直ると分かる理由を残す
        # 走らせる機械の環境変数と関連付けには頼らない
        monkeypatch.setattr(catalog_module, "_builtin_enabled", True)
        monkeypatch.setattr(catalog_module, "_builtin_folder", "")
        monkeypatch.setattr(catalog_module, "_catalog", ScriptCatalog(roots=()))
        monkeypatch.delenv("AVIUTL2_EXE", raising=False)
        monkeypatch.setattr(aup2_module, "_associated_exe", lambda: None)
        _style, report = self._mapped("effect.name=ドア(シーンチェンジ)\n")
        assert (
            report.missing["シーンチェンジ: ドア(シーンチェンジ)（AviUtl2 本体の場所が分からない）"]
            == 1
        )


class TestEntrance:
    def test_the_same_entrance_reads_both_kinds(self, tmp_path: Path) -> None:
        # 〔オブジェクトを読み込む…〕と AI の道具は拡張子で分ける どちらも同じ形で返す
        aup2 = tmp_path / "作品.aup2"
        aup2.write_text(HEAD + text_object(0) + text_object(1, layer=1), encoding="utf-8")
        project = project_with()
        _found, commands, count = aviutl_file_commands(aup2, project, lambda _p: None)
        assert count == 2
        placed = apply(project, commands)
        assert len([c for t in placed.timeline.tracks for c in t.clips]) == 2

    def test_media_places_are_resolved_before_checking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 範囲の確かめは解いた後の場所で見る %Figure% のままでは作品の外の素材を通してしまう
        # 置き場は試験の中で決める 走らせる機械の環境変数や関連付けに頼らない
        monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "共有"))
        monkeypatch.delenv("AVIUTL2_EXE", raising=False)
        monkeypatch.setattr(aup2_module, "_associated_exe", lambda: None)
        aup2 = tmp_path / "作品.aup2"
        aup2.write_text(
            HEAD
            + "[0]\nlayer=0\nframe=0,29\n[0.0]\neffect.name=画像ファイル\n"
            + r"ファイル=%Figure%\星.png"
            + "\n",
            encoding="utf-8",
        )
        (place_written,) = aviutl_file_media(aup2)
        expected = tmp_path / "共有" / "aviutl2" / "Figure" / "星.png"
        assert PureWindowsPath(place_written) == PureWindowsPath(expected)


class TestHiddenSound:
    def test_sound_of_a_hidden_layer_goes_on_its_own_muted_track(self, tmp_path: Path) -> None:
        """分ける方式でも、非表示のレイヤーの音は鳴らさない（PR #590 の Codex の指摘）

        音声トラックは空きで選ぶので、同じ決め方で置くと表示中のレイヤーの音と同じトラックに
        並び、隠していた音が書き出しで鳴る 表示中の音のトラックまでミュートしてもいけない
        """
        sound = tmp_path / "効果音.wav"
        sound.write_bytes(b"")
        item = MediaItem(
            path=sound,
            duration=Fraction(4),
            audio_streams=(
                AudioStreamInfo(
                    index=0,
                    sample_rate=48000,
                    channels=2,
                    time_base=Fraction(1, 48000),
                    codec="pcm",
                ),
            ),
        )

        def sound_object(index: int, layer: int, start: int) -> str:
            return (
                f"[{index}]\nlayer={layer}\nframe={start},{start + 29}\n[{index}.0]\n"
                f"effect.name=音声ファイル\n再生位置=0.000,0.000,再生範囲,0\n再生速度=100.00\n"
                f"ファイル={sound}\nトラック=0\nループ再生=0\n"
                f"[{index}.1]\neffect.name=音声再生\n音量=100.00\n左右=0.00\n"
            )

        text = (
            HEAD + "[layer.0]\nlayer=1\nhide=1\n" + sound_object(0, 0, 0) + sound_object(1, 1, 60)
        )
        project = place(text, project_with(), tmp_path, probe=lambda _path: item)
        audio = [t for t in project.timeline.tracks if t.kind is TrackKind.AUDIO and t.clips]
        assert len(audio) == 2
        assert [t.muted for t in audio] == [False, True]


class TestEmptyLayer:
    def test_settings_of_an_empty_layer_stay_on_its_track(self, tmp_path: Path) -> None:
        # 何も置かないレイヤーの名前とロックは、その番号の空のトラックへ写す 外すと黙って落ちる
        # （PR #590 の CodeRabbit の指摘）
        text = HEAD + "[layer.0]\nlayer=0\nname=控え\nlock=1\n" + text_object(0, layer=1)
        project = place(text, project_with(), tmp_path)
        first = project.timeline.tracks[0]
        assert (first.name, first.locked, first.clips) == ("控え", True, ())
