"""AviUtl2 のグループの届き方と、音のグループ・オーディオバッファの写し方（#595）

期待する数は AviUtl2 v2.1.6a に絵と音を書き出させて測った物（``tools/aviutl_sound_probes.py`` と
``tools/aviutl_generator_probes.py``） 音は、写したエフェクトを左右 1 の音に掛けて大きさで見る
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from sashimono.compat.aviutl.aup2 import Aup2Project, parse_aup2
from sashimono.compat.aviutl.mapping import map_object, map_objects
from sashimono.compat.aviutl.motion import bake_budget
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.looks import aup2_commands
from sashimono.compat.mapped import MappedObject
from sashimono.core.io.serialize import FORMAT_VERSION, project_version
from sashimono.core.model import (
    GROUP_LAYERS,
    AnimatedValue,
    AudioStreamInfo,
    Clip,
    LayerMode,
    MediaItem,
    Project,
    ProjectSettings,
)
from sashimono.core.timebase import FrameRate
from sashimono.engine.audio.mixer import _apply_effects

RATE = FrameRate(30)
SAMPLES = 48000 // 30
HEAD = (
    "[project]\nversion=2010601\n[scene.0]\nscene=0\nname=Root\n"
    "video.width=160\nvideo.height=90\nvideo.rate=30\nvideo.scale=1\naudio.rate=48000\n"
)
SOUND = "音声ファイル\nファイル=C:\\素材\\音.wav"


def _play(volume: str = "100", pan: str = "0") -> str:
    return f"音声再生\n音量={volume}\n左右={pan}"


def _group(volume: str = "100", pan: str = "0", layers: int = 0) -> str:
    return f"グループ制御(音声)\n音量={volume}\n左右={pan}\n対象レイヤー数={layers}"


BUFFER = "オーディオバッファ\nオーディオバッファをクリア=1"


def _text(*objects: tuple[int, tuple[int, int], tuple[str, ...]], off: tuple[int, ...] = ()) -> str:
    """``(レイヤー, (始まり, 終わり), 要素)`` を並べた .aup2 ``off`` は対象から外す順番"""
    lines = [HEAD.rstrip()]
    for number, (layer, (start, end), blocks) in enumerate(objects):
        lines += [f"[{number}]", f"layer={layer}", f"frame={start},{end}"]
        if number in off:
            lines.append("group.control=0")
        for index, block in enumerate(blocks):
            lines += [f"[{number}.{index}]", f"effect.name={block}"]
    return "\n".join(lines) + "\n"


def _items(document: Aup2Project, **hidden: frozenset[int]) -> tuple[list[MappedObject], list[str]]:
    report = CompatibilityReport()
    items = map_objects(document.root.as_exo(), RATE, report=report, **hidden)
    return items, sorted(report.missing)


def _levels(clip: Clip, *, left: float = 1.0, right: float = 1.0) -> np.ndarray:
    """フレームごとの左右の大きさ（フレームの頭の標本）"""
    samples = np.tile(np.array([left, right], np.float32), (clip.duration * SAMPLES, 1))
    heard = _apply_effects(clip, samples, 0, 48000, len(samples), RATE)
    return np.round(heard[::SAMPLES].astype(np.float64), 3)


def _heard(*objects: tuple[int, tuple[int, int], tuple[str, ...]], **more: float) -> np.ndarray:
    """最後のオブジェクトの音"""
    items, missing = _items(parse_aup2(_text(*objects)))
    assert not missing
    return _levels(items[-1].clip, **more)


FULL = (0, 29)


class TestSoundGroup:
    @pytest.mark.parametrize(
        ("volume", "pan", "expected"),
        [
            ("50", "0", (0.5, 0.5)),
            ("200", "0", (2.0, 2.0)),
            ("500", "0", (5.0, 5.0)),
            ("100", "-100", (1.0, 0.0)),
            ("100", "50", (0.5, 1.0)),
        ],
    )
    def test_the_group_scales_the_sound(
        self, volume: str, pan: str, expected: tuple[float, float]
    ) -> None:
        """読み飛ばすと、下げた BGM が元の大きさで鳴る 500 を 1 つの欄に入れると 4 倍で切れる"""
        heard = _heard((0, FULL, (_group(volume, pan),)), (1, FULL, (SOUND, _play())))
        assert heard[15] == pytest.approx(expected)

    def test_the_group_multiplies_with_the_own_value(self) -> None:
        # 置き換えたり足したりすると、もともと下げてあった音の釣り合いが崩れる
        heard = _heard((0, FULL, (_group("50", "50"),)), (1, FULL, (SOUND, _play("50", "50"))))
        assert heard[15] == pytest.approx((0.0625, 0.25), abs=1e-3)

    @pytest.mark.parametrize(
        ("reach", "layer", "expected"), [(1, 1, 0.5), (1, 2, 1.0), (2, 2, 0.5), (0, 9, 0.5)]
    )
    def test_empty_layers_count_toward_the_reach(
        self, reach: int, layer: int, expected: float
    ) -> None:
        # 空のレイヤーを飛ばして数えると、AviUtl2 では届かない音まで小さくなる
        heard = _heard((0, FULL, (_group("50", layers=reach),)), (layer, FULL, (SOUND, _play())))
        assert heard[15, 0] == expected

    def test_a_group_behind_does_not_reach_back(self) -> None:
        # 奥の音まで受け持つと、グループより前に置いた BGM が勝手に小さくなる
        items, _ = _items(
            parse_aup2(_text((0, FULL, (SOUND, _play())), (1, FULL, (_group("50"),))))
        )
        (item,) = items
        assert _levels(item.clip)[15, 0] == 1.0

    def test_a_group_over_a_part_leaves_the_rest(self) -> None:
        # 範囲を見ずに掛けると、グループの外まで小さくなる 端が 1 フレームずれても落ちる
        heard = _heard((0, (10, 19), (_group("50"),)), (1, FULL, (SOUND, _play())))
        assert heard[:, 0].tolist() == [1.0] * 10 + [0.5] * 10 + [1.0] * 10

    def test_motion_runs_on_the_time_of_the_group(self) -> None:
        # クリップの頭から数えると、後から始まる音で動きが最初からやり直しになる
        moving = _group("0,100,直線移動,0")
        heard = _heard((0, FULL, (moving,)), (1, (15, 29), (SOUND, _play())))
        assert heard[:, 0] == pytest.approx([frame / 29 for frame in range(15, 30)], abs=1e-3)

    def test_groups_nest_through_each_other(self) -> None:
        """外は対象 1 で内のグループにしか届かないが、AviUtl2 では中の音も 0.25 になった"""
        heard = _heard(
            (0, FULL, (_group("50", layers=1),)),
            (1, FULL, (_group("50", layers=1),)),
            (2, FULL, (SOUND, _play())),
        )
        assert heard[15, 0] == 0.25

    def test_an_inner_group_off_target_stops_the_outer_one(self) -> None:
        # 内のグループが外れていると、外が全部に届いていても内の分だけになった（0.5）
        text = _text(
            (0, FULL, (_group("50"),)),
            (1, FULL, (_group("50"),)),
            (2, FULL, (SOUND, _play())),
            off=(1,),
        )
        items, missing = _items(parse_aup2(text))
        assert not missing
        assert _levels(items[-1].clip)[15, 0] == 0.5

    def test_a_sound_off_target_is_left_alone(self) -> None:
        # 見出しの印を読まないと、わざと外した声まで一緒に小さくなる
        text = _text((0, FULL, (_group("50"),)), (1, FULL, (SOUND, _play())), off=(1,))
        (item,), missing = _items(parse_aup2(text))
        assert not missing
        assert _levels(item.clip)[15, 0] == 1.0

    def test_a_group_on_a_hidden_layer_does_nothing(self) -> None:
        # AviUtl2 で非表示のレイヤーのグループは効かなかった 効かせると、試しに切った物まで掛かる
        document = parse_aup2(_text((0, FULL, (_group("50"),)), (1, FULL, (SOUND, _play()))))
        (item,), _ = _items(document, hidden=frozenset({1}))
        assert _levels(item.clip)[15, 0] == 1.0

    def test_a_fade_follows_the_ends_of_the_group(self) -> None:
        """音のクリップの端で掛けると、グループの途中から入る音がもう一度小さく始まる"""
        fade = "音量フェード\nイン=0.50\nアウト=0.00"
        heard = _heard((0, FULL, (_group(), fade)), (1, (10, 29), (SOUND, _play())))
        # フレームの真ん中の値 15 フレームで上がり切る
        expected = [min((frame + 0.5) / 15, 1.0) for frame in range(10, 30)]
        assert heard[:, 0] == pytest.approx(expected, abs=1e-3)

    def test_a_filter_we_cannot_read_is_counted(self) -> None:
        # 黙って落とすと、音が違う理由が互換性レポートから分からない
        _, missing = _items(
            parse_aup2(
                _text((0, FULL, (_group(), "知らない音\n量=5")), (1, FULL, (SOUND, _play())))
            )
        )
        assert missing == ["グループ制御(音声)に積んだフィルタ: 知らない音"]

    def test_the_control_itself_is_not_placed(self) -> None:
        # 置くと、何も映らず鳴らない空のクリップがレイヤーに残る
        items, missing = _items(parse_aup2(_text((0, FULL, (_group("50"),)))))
        assert items == []
        assert not missing

    def test_copied_points_stay_inside_the_budget(self) -> None:
        """1 つの動きを受け持つ音の数だけ写す 枠に数えないと、点が際限なく増える"""
        sounds = [(layer, FULL, (SOUND, _play())) for layer in range(1, 6)]
        moving = (0, FULL, (_group("0,100,反復移動,0|3"),))
        document = parse_aup2(_text(moving, *sounds))
        report = CompatibilityReport()
        with bake_budget(100):
            items = map_objects(document.root.as_exo(), RATE, report=report)
        points = sum(
            len(value.keyframes)
            for item in items
            for effect in item.clip.effects
            for value in effect.params.values()
            if isinstance(value, AnimatedValue)
        )
        assert points <= 100
        assert any("多すぎる" in line for line in report.lines())


class TestMonaural:
    @pytest.mark.parametrize(
        ("ratio", "left", "right"),
        [
            ("-100", 1.0, 0.0),
            ("-50", 1.0, 0.5),
            ("0", 1.0, 1.0),
            ("25", 0.75, 1.0),
            ("100", 0.0, 1.0),
        ],
    )
    def test_the_ratio_picks_the_side(self, ratio: str, left: float, right: float) -> None:
        """比率 0 は左 + 右 元のままと読むと、片側だけの声が片耳からしか聞こえない"""
        sound = (SOUND, _play(), f"モノラル化\n比率={ratio}")
        assert _heard((0, FULL, sound), left=1.0, right=0.0)[15] == pytest.approx((left, left))
        assert _heard((0, FULL, sound), left=0.0, right=1.0)[15] == pytest.approx((right, right))

    def test_a_group_mixes_before_it_pans(self) -> None:
        # 振ってから混ぜると、右へ寄せた左だけの音が消える（AviUtl2 は右から鳴った）
        mono = "モノラル化\n比率=0"
        heard = _heard(
            (0, FULL, (_group("100", "100"), mono)),
            (1, FULL, (SOUND, _play())),
            left=1.0,
            right=0.0,
        )
        assert heard[15] == pytest.approx((0.0, 1.0))


class TestAudioBuffer:
    def test_the_buffer_replaces_the_layers_before_it(self) -> None:
        """奥のレイヤーの音だけに掛かる 後のレイヤーまで下げると、足した効果音が小さくなる"""
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, FULL, (SOUND, _play())),
                    (1, FULL, (BUFFER, _play("50"))),
                    (2, FULL, (SOUND, _play())),
                )
            )
        )
        assert not missing
        assert [_levels(item.clip)[15, 0] for item in items] == [0.5, 1.0]

    def test_a_group_reaches_the_sound_and_the_buffer(self) -> None:
        # 片方にしか掛けないと、AviUtl2 で 0.25 の音が 0.5 で鳴る
        items, _ = _items(
            parse_aup2(
                _text(
                    (0, FULL, (_group("50"),)),
                    (1, FULL, (SOUND, _play())),
                    (2, FULL, (BUFFER, _play())),
                )
            )
        )
        assert _levels(items[0].clip)[15, 0] == 0.25

    def test_a_buffer_that_keeps_the_original_is_counted(self) -> None:
        # 元の音に重ねて鳴る（1.5 倍） 黙って落とすと、小さく鳴る理由が分からない
        text = _text(
            (0, FULL, (SOUND, _play())),
            (1, FULL, ("オーディオバッファ\nオーディオバッファをクリア=0", _play("50"))),
        )
        _, missing = _items(parse_aup2(text))
        assert missing == ["オーディオバッファをクリアせずに重ねる"]


def _picture_group(layers: int) -> str:
    return f"グループ制御\nX=100.00\nY=0.00\nZ=0.00\n拡大率=100.000\n対象レイヤー数={layers}"


SHAPE = "図形\n図形の種類=四角形\nサイズ=100"


class TestPictureGroup:
    def _reaches(self, items: list[MappedObject]) -> list[object]:
        return [
            item.clip.source.params[GROUP_LAYERS]
            for item in items
            if item.clip.source is not None and item.clip.is_group
        ]

    @pytest.mark.parametrize(("inner", "expected"), [(1, 2), (3, 4), (0, 0)])
    def test_the_outer_group_follows_the_inner_one(self, inner: int, expected: int) -> None:
        """広げないと、AviUtl2 で外のグループに付いて動く四角が、元の所に残る（ogr14）"""
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, FULL, (_picture_group(1),)),
                    (1, FULL, (_picture_group(inner),)),
                    (2, FULL, (SHAPE,)),
                )
            )
        )
        assert not missing
        assert self._reaches(items) == [expected, inner]

    def test_three_levels_are_followed(self) -> None:
        # 1 段しか広げないと、一番外のグループを動かしても中の絵が付いて来ない
        items, _ = _items(
            parse_aup2(_text(*((layer, FULL, (_picture_group(1),)) for layer in range(3))))
        )
        assert self._reaches(items) == [3, 2, 1]

    def test_an_inner_group_for_a_moment_is_counted(self) -> None:
        # 広げると、内のグループの無い間も余計なレイヤーが動く
        items, missing = _items(
            parse_aup2(_text((0, FULL, (_picture_group(1),)), (1, (0, 9), (_picture_group(1),))))
        )
        assert self._reaches(items) == [1, 1]
        assert missing == [
            "入れ子のグループ制御（内のグループが時間の一部だけ 外の動きを写さない）"
        ]

    @pytest.mark.parametrize(("layers", "counted"), [(1, False), (2, True)])
    def test_an_object_off_target_is_counted_when_reached(self, layers: int, counted: bool) -> None:
        # 届かない物まで数えると直す所の無い記録が残り、届く物を数えないと余計に動く理由が分からない
        text = _text(
            (0, FULL, (_picture_group(layers),)),
            (1, FULL, (SHAPE,)),
            (2, FULL, (SHAPE,)),
            off=(2,),
        )
        _, missing = _items(parse_aup2(text))
        assert bool(missing) == counted

    def test_depth_of_a_group_is_not_counted(self) -> None:
        """Z は写っていて絵も合う（ogr05） 数えると、直っている所を直しに行く"""
        report = CompatibilityReport()
        body = _picture_group(1).replace("Z=0.00", "Z=400.00")
        document = parse_aup2(_text((0, FULL, (body,))))
        item = map_object(document.root.objects[0], RATE, report=report)
        assert item is not None
        (transform,) = (e for e in item.clip.effects if e.kind == "transform")
        depth = transform.params["pos_z"]
        assert isinstance(depth, AnimatedValue) and depth.static == 400.0
        assert not report.missing


@pytest.mark.parametrize("mode", [LayerMode.MIXED, LayerMode.SEPARATED])
def test_the_import_plays_the_group_in_the_old_format(mode: str, tmp_path: Path) -> None:
    """置いた作品でも音が下がり、前の版（0.2.9）の本体で開ける版のまま 新しい置き物を足すと、
    前の版では音のグループだけが消えて元の大きさで鳴る"""
    path = tmp_path / "音.wav"
    path.write_bytes(b"RIFF")
    media = MediaItem(
        path=path,
        duration=Fraction(2),
        audio_streams=(
            AudioStreamInfo(
                index=0, sample_rate=48000, channels=2, time_base=Fraction(1, 48000), codec="pcm"
            ),
        ),
    )
    project = Project.create(
        ProjectSettings(width=160, height=90, frame_rate=RATE, layer_mode=mode)
    )
    text = _text(
        (0, FULL, (_group("50"),)),
        (1, FULL, (f"音声ファイル\nファイル={path}", _play())),
    )
    _, commands = aup2_commands(parse_aup2(text), tmp_path / "作品.aup2", project, lambda _: media)
    for command in commands:
        project = command.apply(project)
    clips = [clip for track in project.timeline.tracks for clip in track.clips]
    (clip,) = clips
    assert _levels(clip)[15, 0] == 0.5
    assert project_version(project) == FORMAT_VERSION == 10
