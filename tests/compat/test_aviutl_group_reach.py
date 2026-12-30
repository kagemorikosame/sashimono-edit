"""AviUtl2 のグループの届き方と、音のグループ・オーディオバッファの写し方（#595）

期待する数は AviUtl2 v2.1.6a に絵と音を書き出させて測った物（``tools/aviutl_sound_probes.py`` と
``tools/aviutl_generator_probes.py``） 音は、写したエフェクトを左右 1 の音に掛けて大きさで見る
"""

from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from random import Random
from typing import Any

import numpy as np
import pytest

from sashimono.compat.aviutl import motion
from sashimono.compat.aviutl.aup2 import Aup2Project, parse_aup2
from sashimono.compat.aviutl.exo import (
    LAYER_LIMIT,
    ExoEntry,
    ExoObject,
    ExoParseError,
    load_exo,
    parse_exo,
)
from sashimono.compat.aviutl.group_reach import (
    COMPOSITE,
    GROUP_CONTROL,
    REACH_KEY,
    SoundControl,
    _window,
    still_in_composites,
    with_sound_controls,
)
from sashimono.compat.aviutl.mapping import map_exo, map_object, map_objects
from sashimono.compat.aviutl.motion import BakeTally, animated_value, bake_budget, is_curved
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.looks import aup2_commands, exo_commands, template_placement
from sashimono.compat.mapped import MappedObject
from sashimono.core.commands import AddClip, Command
from sashimono.core.io.serialize import FORMAT_VERSION, project_version
from sashimono.core.model import (
    GROUP_LAYERS,
    AnimatedValue,
    AudioStreamInfo,
    Clip,
    Interpolation,
    Keyframe,
    LayerMode,
    MediaItem,
    PictureWalk,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
    moved_by,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.engine.audio.mixer import _apply_effects
from sashimono.engine.shapes3d import stands_in_3d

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


GROUP = _group()
MONO = "モノラル化\n比率=0"
PANNED = "音量調整\n音量=100\n左右=100"
SCENE = "シーン\nシーン=1"


def _scene_draw(pan: str = "0") -> str:
    return f"映像再生\n音量=100\n左右={pan}"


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


def _items(
    document: Aup2Project, hidden: frozenset[int] = frozenset()
) -> tuple[list[MappedObject], list[str]]:
    report = CompatibilityReport()
    items = map_objects(document.root.as_exo(), RATE, report=report, hidden=hidden)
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


class TestBlurredLights:
    """グループ制御に積んだ モーションブラー と光（#595 の ``fad_by_group_motion_*``）"""

    BLUR = "モーションブラー\n間隔=1.00\n分解能=10"
    LIGHT = ("フレア", "標準描画")

    def _noted(self, *objects: Any, off: tuple[int, ...] = (), hidden: int = -1) -> bool:
        _, missing = _items(parse_aup2(_text(*objects, off=off)), frozenset({hidden}))
        return any("グループ制御のモーションブラー" in line for line in missing)

    def test_the_brighter_light_is_reported(self) -> None:
        """AviUtl2 では光が 2 倍近く明るくなる 黙って読むと、暗くなった理由が分からない"""
        group = (0, FULL, ("グループ制御\n対象レイヤー数=1", self.BLUR))
        for name in ("フレア", "レンズフレア"):
            assert self._noted(group, (1, FULL, (name, "標準描画")))

    def test_what_is_not_changed_is_not_reported(self) -> None:
        """届かない光やふつうの絵まで数えると、同じ絵が出ているのに直せない物として出る"""
        group = (0, FULL, ("グループ制御\n対象レイヤー数=1", self.BLUR))
        assert not self._noted(group, (1, FULL, ("図形", "標準描画")))
        assert not self._noted(group, (2, FULL, self.LIGHT))
        assert not self._noted(group, (1, (60, 89), self.LIGHT))
        assert not self._noted(group, (1, FULL, self.LIGHT), off=(1,))
        plain = (0, FULL, ("グループ制御\n対象レイヤー数=1", "ぼかし\n範囲=5"))
        assert not self._noted(plain, (1, FULL, self.LIGHT))
        layer = _items(parse_aup2(_text(group)))[0][0].layer
        assert not self._noted(group, (1, FULL, self.LIGHT), hidden=layer)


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

    @staticmethod
    def _moving_group(limit: int) -> tuple[np.ndarray, list[str]]:
        """30 フレームの間 0 と 100 を行き来するグループを、焼ける点 ``limit`` までで読む"""
        text = _text((0, FULL, (_group("0,100,反復移動,0|3"),)), (1, FULL, (SOUND, _play())))
        report = CompatibilityReport()
        with bake_budget(limit):
            (item,) = map_objects(parse_aup2(text).root.as_exo(), RATE, report=report)
        return _levels(item.clip), sorted(report.missing)

    def test_the_motion_of_the_group_is_paid_for_once(self) -> None:
        """2 度読むと枠が 2 重に減り、2 度目だけ止まって、音が消えたのに記録が残らない"""
        whole, missing = self._moving_group(1000)
        assert not missing
        assert whole[:, 0].max() > 0.5
        text = _text((0, FULL, (_group("0,100,反復移動,0|3"),)), (1, FULL, (SOUND, _play())))
        (item,), _ = _items(parse_aup2(text))
        kept = sum(
            len(value.keyframes)
            for effect in item.clip.effects
            for value in effect.params.values()
            if isinstance(value, AnimatedValue)
        )
        # 作品に残る点とちょうど同じ枠で足りる
        tight, missing = self._moving_group(kept)
        assert not missing
        assert tight.tolist() == whole.tolist()

    def test_a_group_stopped_by_the_budget_is_counted(self) -> None:
        # 先頭の値（0）で止まると音が消える 記録が無いと、理由の分からない無音になる
        heard, missing = self._moving_group(3)
        assert heard[:, 0].max() == 0.0
        assert missing

    def test_a_fade_split_by_an_inner_group_runs_once(self) -> None:
        """両端がそろうだけでそのまま積むと、フェードが 2 回掛かり、外れた区間まで下がる"""
        fade = "音量フェード\nイン=0.50\nアウト=0.00"
        text = _text(
            (0, FULL, (_group(), fade)),
            (1, (5, 9), (_group(),)),
            (2, FULL, (SOUND, _play())),
            off=(1,),
        )
        items, missing = _items(parse_aup2(text))
        assert not missing
        expected = [1.0 if 5 <= frame <= 9 else min((frame + 0.5) / 15, 1.0) for frame in range(30)]
        assert _levels(items[-1].clip)[:, 0] == pytest.approx(expected, abs=1e-3)

    @pytest.mark.parametrize("span", [(0, 107_999), (15, 107_980)])
    def test_a_long_group_is_not_read_frame_by_frame(
        self, span: tuple[int, int], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """1 時間の反復移動を全フレーム引き比べると、読み込みが 10 秒を越えて止まって見える"""
        moving = _group("0,100,反復移動,0|30")
        document = parse_aup2(_text((0, (0, 107_999), (moving,)), (1, span, (SOUND, _play()))))
        reads = 0
        original = AnimatedValue.at

        def counted(value: AnimatedValue, frame: float) -> float:
            nonlocal reads
            reads += 1
            return original(value, frame)

        monkeypatch.setattr(AnimatedValue, "at", counted)
        (item,) = _items(document)[0]
        assert any(effect.kind == "audio_volume" for effect in item.clip.effects)
        assert reads < 1000

    def test_a_curve_cut_at_both_ends_keeps_its_values(self) -> None:
        # 頭を切って変わった形から終わりの値を取ると、最後のフレームだけ音が跳ぶ
        ease = Keyframe(0, 0.0, Interpolation.EASE_IN, curve="quint")
        value = AnimatedValue(keyframes=(ease, Keyframe(8, 300.0)))
        window = _window(value, 100.0, 2, 5, 3, 11)
        inside = [window.at(5 + f) for f in range(3)]
        assert inside == pytest.approx([value.at(2 + f) for f in range(3)])

    def test_only_the_cut_curve_is_held_by_frames(self) -> None:
        """切っていない区間までフレームごとに持つと、点が増えて枠を使い切り、動きが止まる"""
        back = Interpolation.EASE_IN_OUT
        value = AnimatedValue(
            keyframes=(
                Keyframe(0, 0.0, back, curve="back"),
                Keyframe(20, 100.0, back, curve="back"),
                Keyframe(1000, 50.0, back, curve="back"),
                Keyframe(1020, 200.0),
            )
        )
        window = _window(value, 100.0, 10, 0, 1000, 1000)
        assert [window.at(f) for f in range(1000)] == pytest.approx(
            [value.at(10 + f) for f in range(1000)]
        )
        assert len(window.keyframes) < 30

    @pytest.mark.parametrize("picture", [False, True])
    def test_deep_nests_are_read(self, picture: bool) -> None:
        """自分を呼ぶ形で探すと、1000 段ほどの入れ子で読み込み全体が止まる"""
        control = _picture_group(1) if picture else _group("100", layers=1)
        last = (SHAPE,) if picture else (SOUND, _play())
        groups = [(layer, FULL, (control,)) for layer in range(1500)]
        items, missing = _items(parse_aup2(_text(*groups, (1500, FULL, last))))
        assert not missing
        assert len(items) == (1501 if picture else 1)

    @staticmethod
    def _points(items: list[MappedObject]) -> int:
        return sum(
            len(value.keyframes)
            for item in items
            for effect in item.clip.effects
            for value in effect.params.values()
            if isinstance(value, AnimatedValue)
        )

    def test_no_frames_are_made_without_room(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """作ってから枠を見ると、枠が尽きた後も長い音の数だけ計算しては捨て、読み込みが止まる"""
        eased = AnimatedValue(
            keyframes=(
                Keyframe(0, 0.0, Interpolation.EASE_IN_OUT, curve="back"),
                Keyframe(12_000, 100.0),
            )
        )
        volume = registry.require("audio_volume").create(volume=eased)
        control = SoundControl(layer=1, start=0, end=12_000, volume=(volume,))
        clip = Clip(timeline_start=10, duration=11_000)
        item = MappedObject(clip=clip, layer=2, kind="音声ファイル")
        reads = 0
        original = AnimatedValue.at

        def counted(value: AnimatedValue, frame: float) -> float:
            nonlocal reads
            reads += 1
            return original(value, frame)

        monkeypatch.setattr(AnimatedValue, "at", counted)
        report = CompatibilityReport()
        with bake_budget(100) as tally:
            with_sound_controls([item], [control], report, fps=30.0)
        assert reads < 100
        assert tally.stopped == 1

    @pytest.mark.parametrize(("room", "applied"), [(3, 1), (6, 2), (0, 0)])
    def test_the_edges_of_a_still_control_are_counted(self, room: int, applied: int) -> None:
        """止めた値の境目の点を数えないと、枠が尽きた後も音の数だけ点が増え続ける"""
        sounds = [(layer, FULL, (SOUND, _play())) for layer in range(1, 6)]
        document = parse_aup2(_text((0, (10, 19), (_group("50"),)), *sounds))
        report = CompatibilityReport()
        with bake_budget(room):
            items = map_objects(document.root.as_exo(), RATE, report=report)
        assert self._points(items) == room
        assert [_levels(item.clip)[15, 0] for item in items].count(0.5) == applied
        # 当てなかった分は、下がるはずの音が元の大きさで鳴る 理由を残す
        left_out = "音のグループ・オーディオバッファ（焼く点が多すぎるので当てない）"
        assert report.missing[left_out] == 5 - applied

    def test_a_curved_group_uses_the_midpoint_formula(self) -> None:
        """中間点を前の近似や直線で写すと、折り返しのそばで音の大きさが AviUtl2 とずれる"""
        line = "0,100,20,補間移動,0"
        text = _text((0, FULL, (_group(line),)), (1, (5, 24), (SOUND, _play())))
        text = text.replace("frame=0,29", "frame=0,12,29")
        with bake_budget() as tally:
            scratch = tally.scratch
            (item,), missing = _items(parse_aup2(text))
        curve = animated_value(line, points=(0, 12, 29), log=CompatibilityReport(), label="")
        assert len(curve.keyframes) > 3
        expected = [curve.at(frame) / 100.0 for frame in range(5, 25)]
        assert _levels(item.clip)[:20, 0] == pytest.approx(expected, abs=1e-3)
        assert not missing
        # 補間移動の点は、回転や反復移動を焼いてみる枠を使わない
        assert (tally.scratch, tally.baked) == (scratch, 0)
        assert tally.left < motion._BAKE_BUDGET

    @pytest.mark.parametrize("curve_first", [True, False])
    def test_a_curved_group_goes_straight_before_the_other_motion_stops(
        self, curve_first: bool
    ) -> None:
        """先に取った曲線のせいで枠が尽きると、後ろの反復移動が先頭の値で止まり、音量や左右が
        動かなくなる"""
        curve, swing = "0,100,20,補間移動,0", "-50,50,反復移動,0|3"
        group = _group(curve, swing) if curve_first else _group("100", swing)
        extra = () if curve_first else (f"音量調整\n音量={curve}\n左右=0",)
        sounds = [(layer, FULL, (SOUND, _play())) for layer in (1, 2)]
        text = _text((0, FULL, (group, *extra)), *sounds)
        objects = parse_aup2(text.replace("frame=0,29", "frame=0,12,29", 1)).root.as_exo()

        def read(
            room: int | None,
        ) -> tuple[list[list[AnimatedValue]], tuple[str, ...], BakeTally]:
            report = CompatibilityReport()
            with bake_budget(room) as tally:
                items = map_objects(objects, RATE, report=report)
            moving = [
                [
                    value
                    for effect in item.clip.effects
                    for value in effect.params.values()
                    if isinstance(value, AnimatedValue) and value.is_animated
                ]
                for item in items
            ]
            return moving, report.lines(), tally

        (whole, _), lines, _ = read(None)
        assert not any("枠に入らない" in line for line in lines)
        (swinging,) = (value for value in whole if not is_curved(value))
        points = sum(len(value.keyframes) for value in whole)
        # 1 つ目の音は曲線のまま入り、2 つ目は反復移動と、直線へ戻した 3 点だけが入る
        (first, second), lines, tally = read(points + len(swinging.keyframes) + 3)
        assert first == whole
        assert swinging in second
        (straight,) = (value for value in second if value != swinging)
        keys = [(key.frame, key.value) for key in straight.keyframes]
        assert keys == [(0, 0.0), (12, 100.0), (29, 20.0)]
        assert (tally.left, tally.stopped) == (0, 0)
        assert any("補間移動の区切りが焼く枠に入らない" in line for line in lines)

    @staticmethod
    def _curve_and_swing() -> tuple[str, int, int]:
        """曲線の左右と反復移動の音量を持つグループの .aup2 と、反復移動・曲線の点の数"""
        swing, curve = "0,100,反復移動,0|3", "-50,50,0,補間移動,0"
        text = _text((0, FULL, (_group(swing, curve),)), (1, FULL, (SOUND, _play())))
        counts = [
            len(
                animated_value(
                    line, points=(0, 12, 29)[:: 2 if line is swing else 1], log=report, label=""
                ).keyframes
            )
            for report in (CompatibilityReport(),)
            for line in (swing, curve)
        ]
        return text.replace("frame=0,29", "frame=0,12,29", 1), counts[0], counts[1]

    @staticmethod
    def _swings(item: MappedObject, points: int) -> bool:
        return any(
            isinstance(value, AnimatedValue) and len(value.keyframes) == points
            for effect in item.clip.effects
            for value in effect.params.values()
        )

    @pytest.mark.parametrize("spare", [0, 1, 10])
    def test_the_straight_copy_is_read_from_the_same_room(
        self, spare: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """1 度目の読み込みが使った残りから読み直すと、焼けていた反復移動が先頭の値で止まり、
        音量 0 のまま、理由も残さずに音が消える"""
        text, swing, curve = self._curve_and_swing()
        # 焼いてみる枠は 1 度分と少しだけ 出力の枠は、曲線を写すには 1 点足りない
        monkeypatch.setattr(motion, "_SCRATCH_BUDGET", swing + spare)
        report = CompatibilityReport()
        with bake_budget(swing + curve - 1) as tally:
            (item,) = map_objects(parse_aup2(text).root.as_exo(), RATE, report=report)
        assert any("直線で結んだ" in line for line in report.lines())
        assert self._swings(item, swing)
        assert tally.stopped == 0
        assert not any("先頭の値で止めた" in line for line in report.lines())

    def test_a_motion_stopped_only_in_the_straight_copy_is_told(self) -> None:
        """直線の写しでだけ止まった動きの記録を捨てると、動かない音の理由が分からない
        使わなかった写しの記録まで残すと、動いている物を止めたと数える"""

        def build(log: CompatibilityReport) -> bool:
            straight = motion._straight.get()
            if straight:
                motion._too_many(log, "止まった動き")
            return straight

        report = CompatibilityReport()
        with bake_budget() as tally:
            value, lined = motion.borrowed_pair(build, report, lambda _made: True)
            assert not value and lined is not None
            assert not report.lines() and tally.stopped == 0
            # 受け持つ音の数だけ受け取っても、読み直したのは 1 度なので 1 度だけ数える
            assert lined.value
            lined.adopt(report)
            lined.adopt(report)
            assert tally.stopped == 1
        assert sum(report.missing.values()) == 1

    def test_a_control_left_out_is_not_said_to_go_straight(self) -> None:
        """直線にしても入らず当てなかった制御まで「直線で結んだ」と残すと、音が変わらない訳を
        取り違える"""
        curve = "0,100,20,補間移動,0"
        sounds = [(layer, FULL, (SOUND, _play())) for layer in (1, 2)]
        text = _text((0, (5, 24), (_group(curve),)), *sounds)
        objects = parse_aup2(text.replace("frame=5,24", "frame=5,12,24", 1)).root.as_exo()

        def read(room: int | None) -> tuple[list[MappedObject], CompatibilityReport, BakeTally]:
            report = CompatibilityReport()
            with bake_budget(room) as tally:
                return map_objects(objects, RATE, report=report), report, tally

        (whole, _), _, _ = read(None)
        points = self._points([whole])
        # 1 つ目の音は曲線のまま入り、2 つ目は境目の 3 点にも足りない
        (first, second), report, _ = read(points + 2)
        assert self._points([first]) == points
        assert _levels(second.clip)[8, 0] == 1.0
        assert report.missing["音のグループ・オーディオバッファ（焼く点が多すぎるので当てない）"]
        assert not any("直線で結んだ" in line for line in report.lines())

    def test_a_failed_curve_leaves_the_room_for_the_retry(self) -> None:
        """曲線で写してみた手間を出力の枠から引くと、直線で写し直す分の枠が足りなくなり、
        入るはずの反復移動が先頭の値で止まる"""
        text, swing, curve = self._curve_and_swing()
        report = CompatibilityReport()
        with bake_budget(swing + curve - 1) as tally:
            # 読むのに 1 度分使うと、焼いてみる枠は空になる
            tally.scratch = swing
            (item,) = map_objects(parse_aup2(text).root.as_exo(), RATE, report=report)
        assert self._swings(item, swing)
        # 残るのは反復移動と、直線へ戻した 3 点だけ
        assert tally.left == curve - 1 - 3

    def test_a_two_value_curve_is_not_said_to_go_straight(self) -> None:
        # 値が 2 つの補間移動に戻す中間点は無い 直線にしたと書くと、止まった訳を取り違える
        text = _text((0, FULL, (_group("0,100,補間移動,0"),)), (1, FULL, (SOUND, _play())))
        report = CompatibilityReport()
        with bake_budget(1) as tally:
            map_objects(parse_aup2(text).root.as_exo(), RATE, report=report)
        assert tally.stopped == 1
        assert not any("直線で結んだ" in line for line in report.lines())

    def test_a_dropped_control_gives_its_points_back(self) -> None:
        """当てなかった制御の点が枠に残ると、点が足りるはずの後ろのグループまで当たらず、
        下がるはずの音が元の大きさで鳴る"""
        inner = (_group("50"), "音量調整\n音量=50\n左右=0")
        document = parse_aup2(
            _text((0, (10, 19), (_group("20"),)), (1, (10, 19), inner), (2, FULL, (SOUND, _play())))
        )
        report = CompatibilityReport()
        # 内のグループは 3 点の欄が 2 つ要り、4 点では 1 つ目を写した後で捨てる 外は 3 点で足りる
        with bake_budget(4) as tally:
            (item,) = map_objects(document.root.as_exo(), RATE, report=report)
        assert _levels(item.clip)[15, 0] == pytest.approx(0.2)
        assert (tally.left, tally.baked) == (1, 3)
        # 捨てた事の記録は戻さない
        assert (
            report.missing["音のグループ・オーディオバッファ（焼く点が多すぎるので当てない）"] == 1
        )

    def test_a_control_is_not_applied_by_halves(self) -> None:
        # 500% は 2 つの音量調整で写す 動く方だけ枠で落とすと、残りの 4 倍が全部の音に掛かる
        loud = _group("0,500,直線移動,0")
        document = parse_aup2(_text((0, (10, 19), (loud,)), (1, FULL, (SOUND, _play()))))
        for room in range(8):
            with bake_budget(room):
                (item,) = map_objects(document.root.as_exo(), RATE, report=CompatibilityReport())
            assert _levels(item.clip)[10, 0] in (0.0, 1.0)

    def test_a_moving_fade_uses_the_value_of_each_frame(self) -> None:
        """AviUtl2 は動く イン をそのフレームの長さで掛けた 先頭の 0.1 秒で止めると、4 フレーム目
        から元の大きさで鳴る"""
        fade = "音量フェード\nイン=0.10,1.00,直線移動,0\nアウト=0.00"
        heard = _heard((0, FULL, (_group(), fade)), (1, (10, 29), (SOUND, _play())))
        expected = [(f + 0.5) / (30 * (0.1 + 0.9 * f / 29)) for f in range(10, 30)]
        assert heard[:, 0] == pytest.approx(expected, abs=1e-3)

    def test_a_moving_fade_out_of_room_is_counted(self) -> None:
        # 黙って先頭の長さで止めると、フェードが短い理由を追えない
        fade = "音量フェード\nイン=0.10,1.00,直線移動,0\nアウト=0.00"
        text = _text((0, FULL, (_group(), fade)), (1, (10, 29), (SOUND, _play())))
        report = CompatibilityReport()
        with bake_budget(10) as tally:
            map_objects(parse_aup2(text).root.as_exo(), RATE, report=report)
        assert tally.stopped == 1
        assert any("焼く点が多すぎる" in line for line in report.missing)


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

    @pytest.mark.parametrize(
        ("control", "sound"),
        [
            ((GROUP, MONO), (SCENE, _scene_draw("100"))),
            ((GROUP, MONO), (SCENE, _scene_draw(), PANNED)),
            ((GROUP, MONO), (SOUND, _play(), PANNED)),
            ((GROUP, PANNED, MONO), (SOUND, _play())),
            ((GROUP,), (SOUND, _play(), PANNED, MONO)),
            ((GROUP,), (SCENE, _scene_draw("100"), MONO)),
        ],
        ids=["シーン", "シーンの音量調整", "音量調整", "グループの中", "物の中", "シーンの中"],
    )
    def test_every_pan_comes_after_the_mixing(
        self, control: tuple[str, ...], sound: tuple[str, ...]
    ) -> None:
        """左右を持つ欄はどれも混ぜた後に掛かる 並びのまま積むと、左だけの音が無音になる
        （AviUtl2 はどれも 0.0 / 1.0 で鳴った）"""
        items, _ = _items(parse_aup2(_text((0, FULL, control), (1, FULL, sound))))
        assert _levels(items[-1].clip, right=0.0)[15] == pytest.approx((0.0, 1.0))

    def test_a_movie_pans_after_the_mixing(self) -> None:
        # 動画の音は別の欄に積む そちらだけ順が違うと、動画の声だけが消える
        movie = (
            "動画ファイル\nファイル=C:\\素材\\動画.mp4\n音声付き=1",
            "映像再生\n音量=100\n左右=0",
            PANNED,
        )
        items, _ = _items(parse_aup2(_text((0, FULL, (GROUP, MONO)), (1, FULL, movie))))
        sound = replace(items[-1].clip, effects=items[-1].audio_effects)
        assert _levels(sound, right=0.0)[15] == pytest.approx((0.0, 1.0))

    def test_a_buffer_mixes_what_was_already_panned(self) -> None:
        # バッファの混ぜ方まで前へ出すと、AviUtl2 で無音になる音が右から鳴る
        items, _ = _items(
            parse_aup2(_text((0, FULL, (SCENE, _scene_draw("100"))), (1, FULL, (BUFFER, MONO))))
        )
        assert _levels(items[0].clip, right=0.0)[15] == pytest.approx((0.0, 0.0))

    def test_two_mixers_keep_their_order(self) -> None:
        """比率の分の音量調整まで後ろへ回すと、比率 100（右だけ）の左だけの音が消えずに鳴る"""
        right_only = "モノラル化\n比率=100"
        sound = (SOUND, _play(), right_only, PANNED)
        heard = _heard((0, FULL, (GROUP, MONO)), (1, FULL, sound), left=1.0, right=0.0)
        assert heard[15] == pytest.approx((0.0, 0.0))


@pytest.mark.parametrize("on_group", [True, False])
def test_a_fade_without_lines_takes_half_a_second(on_group: bool) -> None:
    """行の無い フェード を 0 秒と読むと、AviUtl2 で両端が消える音が急に始まって切れる"""
    fade = ("音量フェード",)
    control = (GROUP, *(fade if on_group else ()))
    sound = (SOUND, _play(), *(() if on_group else fade))
    heard = _heard((0, FULL, control), (1, FULL, sound))
    assert heard[0, 0] < 0.1 and heard[29, 0] < 0.1
    assert heard[15, 0] > 0.9


def _first_generation(
    *objects: tuple[int, tuple[str, ...]],
) -> tuple[list[MappedObject], list[str]]:
    """AviUtl1 の .exo として読んだ物 ``(レイヤー, 要素)`` の並び"""
    lines = ["[exedit]", "width=160", "height=90", "rate=30", "scale=1", "length=30"]
    for number, (layer, blocks) in enumerate(objects):
        lines += [f"[{number}]", "start=1", "end=30", f"layer={layer}"]
        for index, block in enumerate(blocks):
            lines += [f"[{number}.{index}]", f"_name={block}"]
    exo = parse_exo("\n".join(lines) + "\n")
    assert exo.generation == 1
    report = CompatibilityReport()
    return map_objects(exo, RATE, report=report), sorted(report.missing)


class TestFirstGeneration:
    """AviUtl1 の音とグループは測っていない AviUtl2 の決まりを当てると、今まで読めていた .exo の
    音と絵が理由なく変わるので、前の読み方のままにする"""

    @pytest.mark.parametrize(
        ("ratio", "expected"), [("0", (1.0, 0.0)), ("50", (0.75, 0.25)), ("100", (0.5, 0.5))]
    )
    def test_the_ratio_still_means_the_amount(
        self, ratio: str, expected: tuple[float, float]
    ) -> None:
        # AviUtl2 の決まり（0 は左 + 右）を当てると、0 のままの音まで両側から鳴り出す
        sound = ("音声ファイル\nfile=a.wav", f"モノラル化\n比率={ratio}", "標準再生\n音量=100.0")
        (item,), missing = _first_generation((1, sound))
        assert not missing
        assert _levels(item.clip, right=0.0)[15] == pytest.approx(expected)

    def test_a_volume_over_the_limit_stays_one_effect(self) -> None:
        # 足した 1 つで 400% を越えさせると、確かめていない大きさで鳴る
        (item,), _ = _first_generation((1, ("音声ファイル\nfile=a.wav", "標準再生\n音量=500.0")))
        assert [(e.kind, e.fixed) for e in item.clip.effects] == [("audio_volume", True)]
        assert _levels(item.clip)[15, 0] == 4.0

    def test_groups_are_read_one_by_one(self) -> None:
        # 広げると、前は動かなかったレイヤーまで動く 音のグループは数えるだけで音を変えない
        items, missing = _first_generation(
            (1, (_picture_group(1),)),
            (2, (_picture_group(1),)),
            (3, (_group("50"),)),
            (4, ("音声ファイル\nfile=a.wav", "標準再生\n音量=100.0")),
        )
        reaches = [i.clip.source.params[GROUP_LAYERS] for i in items[:2] if i.clip.source]
        assert reaches == [1, 1]
        assert missing == ["オブジェクト: グループ制御(音声)（音量・左右を既定から動かした物）"]
        assert _levels(items[-1].clip)[15, 0] == 1.0

    def test_a_group_without_the_line_still_reaches_one(self) -> None:
        # AviUtl2 の省略値を当てると、前は動かなかった 2 本目からの絵が .exo を開き直すだけで動く
        bare = _picture_group(1).replace("\n対象レイヤー数=1", "")
        (item,), _ = _first_generation((1, (bare,)))
        assert item.clip.source is not None and item.clip.source.params[GROUP_LAYERS] == 1

    def test_a_pan_before_the_mixing_stays_before(self) -> None:
        # 順を測ったのは AviUtl2 だけ 入れ替えると、.exo の音の左右が開き直すだけで変わる
        sound = ("音声ファイル\nfile=a.wav", PANNED, "モノラル化\n比率=100", "標準再生\n音量=100.0")
        (item,), _ = _first_generation((1, sound))
        assert _levels(item.clip, right=0.0)[15] == pytest.approx((0.0, 0.0))

    def test_a_moving_region_still_stops_at_its_first_value(self) -> None:
        # 動かすと、前は止まっていた範囲が動き出す 止めたことは今までどおり数える
        (item,), missing = _first_generation(
            (1, ("部分フィルタ\nサイズ=100,200,直線移動,0\nマスクの種類=円", "単色化\n強さ=100"))
        )
        (region,) = (e for e in item.clip.effects if e.kind == "partial_filter")
        width = region.params["region_width"]
        assert isinstance(width, AnimatedValue) and not width.is_animated
        assert width.static == 100.0
        assert "部分フィルタの大きさが動く（最初の値で止める）" in missing

    @pytest.mark.parametrize(("shape", "aspect"), [("円", 100.0), ("四角形", 100.0)])
    def test_a_still_region_stays_in_the_range(self, shape: str, aspect: float) -> None:
        """範囲へ収めずに渡すと、前に読めていた .exo のぼけ方が、読み直しただけで変わる"""
        (item,), _ = _first_generation(
            (1, (f"部分フィルタ\nサイズ=400\nぼかし=600\nマスクの種類={shape}", "単色化\n強さ=100"))
        )
        (region,) = (e for e in item.clip.effects if e.kind == "partial_filter")
        assert region.params["feather"] == AnimatedValue(1000.0)
        assert region.params["feather_aspect"] == AnimatedValue(aspect)

    def test_only_the_stopped_item_of_a_region_is_counted(self) -> None:
        # まとめて見ると、ぼかしを動かしていないのに「ぼかしが動く」と出て、探す所を間違える
        body = "部分フィルタ\nサイズ=100,200,反復移動,0|3\nぼかし=5\nマスクの種類=円"
        report = CompatibilityReport()
        text = "[exedit]\nwidth=160\nheight=90\nrate=30\nscale=1\nlength=30\n"
        text += f"[0]\nstart=1\nend=30\nlayer=1\n[0.0]\n_name={body}\n"
        with bake_budget(0):
            map_objects(parse_exo(text), RATE, report=report)
        assert "部分フィルタのぼかしが動く（最初の値で止める）" not in report.missing


class TestOwnSound:
    """グループを使わない .aup2 でも、AviUtl2 と違って鳴っていた 3 つ（音は測った）"""

    def test_a_scene_keeps_its_own_volume(self) -> None:
        # 読み飛ばすと、シーンごと下げた BGM が元の大きさで鳴る
        scene = ("シーン\nシーン=1", "映像再生\n音量=50\n左右=0")
        (item,), _ = _items(parse_aup2(_text((0, FULL, scene))))
        assert _levels(item.clip)[15, 0] == 0.5

    def test_a_filter_on_a_movie_goes_to_its_sound(self) -> None:
        """絵の側に残すと、絵と音を分けて置く方式で音量調整が鳴らない"""
        movie = (
            "動画ファイル\nファイル=C:\\素材\\動画.mp4\n音声付き=1",
            "音量調整\n音量=50\n左右=0",
            "映像再生\n音量=100\n左右=0",
        )
        (item,), _ = _items(parse_aup2(_text((0, FULL, movie))))
        assert not [e for e in item.clip.effects if e.kind == "audio_volume"]
        assert _levels(replace(item.clip, effects=item.audio_effects))[15, 0] == 0.5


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


def _place(body: str, points: str = "0,20,59") -> list[tuple[float, float]]:
    """部分フィルタの範囲の中心（右と上が正）を 20 フレームおきに"""
    head = f"部分フィルタ\n{body}\nサイズ=300\nマスクの種類=円"
    text = _text((0, (0, 59), (head, "単色化\n強さ=100"))).replace("frame=0,59", f"frame={points}")
    (item,), missing = _items(parse_aup2(text))
    assert not missing
    (region,) = (e for e in item.clip.effects if e.kind == "partial_filter")
    x, y = region.params["center_x"], region.params["center_y"]
    assert isinstance(x, AnimatedValue) and isinstance(y, AnimatedValue)
    return [(x.at(frame), y.at(frame)) for frame in (6, 24, 42)]


class TestTwoAxes:
    """X と Y だけの組（部分フィルタ・基本出力） 数は AviUtl2 に描かせた円の中心"""

    def test_a_curve_uses_the_partner(self) -> None:
        # 1 行ずつ読むと 33 画素、Z もある組と同じ式だと 9 画素、範囲が物からずれて動く
        found = _place("X=-500,500,0,補間移動,0\nY=0,300,-300,補間移動,0\nGroup=1")
        for (x, y), (wide, down) in zip(
            found, ((-116.0, 146.0), (498.0, 254.5), (274.0, -29.0)), strict=True
        ):
            assert x == pytest.approx(wide, abs=0.8)
            assert y == pytest.approx(-down, abs=0.8)

    def test_a_turning_move_goes_straight(self) -> None:
        # 3 軸の角度と見て回すと、範囲が動かずに残る
        found = _place("X=-300,300,直線移動(回転),0\nY=0,200,直線移動(回転),0\nGroup=1", "0,59")
        for (x, y), (wide, down) in zip(
            found, ((-239.0, 20.0), (-56.0, 81.0), (127.0, 142.5)), strict=True
        ):
            assert x == pytest.approx(wide, abs=0.8)
            assert y == pytest.approx(-down, abs=0.8)

    def test_a_basic_output_is_two_axes(self) -> None:
        # Z の行が抜けた 3 軸の組と見ると、フレームバッファの絵が 9 画素ずれて動く（cur01）
        place = "基本出力\nX=-500,500,0,補間移動,0\nY=0,300,-300,補間移動,0\nGroup=1"
        text = _text((0, (0, 59), ("フレームバッファ", place)))
        (item,), _ = _items(parse_aup2(text.replace("frame=0,59", "frame=0,20,59")))
        (placed,) = (e for e in item.clip.effects if e.kind == "transform")
        x, y = placed.params["pos_x"], placed.params["pos_y"]
        assert isinstance(x, AnimatedValue) and isinstance(y, AnimatedValue)
        for frame, wide, down in ((6, -116.0, 146.0), (24, 498.0, 254.5), (42, 274.0, -29.0)):
            assert x.at(frame) == pytest.approx(wide, abs=0.8)
            assert y.at(frame) == pytest.approx(-down, abs=0.8)

    def test_a_missing_line_does_not_make_two_axes(self) -> None:
        """標準描画 の Z の行が抜けた物まで 2 軸と見ると、行を書いた時と違う道を通る（cur03）"""
        places = []
        for third in ("Z=0.00\n", ""):
            draw = f"標準描画\nX=-500,500,0,補間移動,0\nY=0,300,-300,補間移動,0\n{third}Group=1"
            text = _text((0, (0, 59), (SHAPE, draw))).replace("frame=0,59", "frame=0,20,59")
            (item,), _ = _items(parse_aup2(text))
            (placed,) = (e for e in item.clip.effects if e.kind == "transform")
            places.append((placed.params["pos_x"], placed.params["pos_y"]))
        assert places[0] == places[1]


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

    @pytest.mark.parametrize("nested", [False, True])
    def test_a_reach_without_the_line_is_everything(self, nested: bool) -> None:
        """AviUtl2 は行の無いグループで手前の全部を動かした（ogr15・ogr16） 1 と読むと、
        2 本目からの絵が元の所に残り、入れ子でも記録が出ない"""
        bare = _picture_group(1).replace("\n対象レイヤー数=1", "")
        inner = ((1, FULL, (_picture_group(1),)),) if nested else ()
        items, missing = _items(
            parse_aup2(_text((0, FULL, (bare,)), *inner, (2, FULL, (SHAPE,)), (3, FULL, (SHAPE,))))
        )
        assert not missing
        assert self._reaches(items) == [0, *([1] if nested else [])]

    def test_a_broken_reach_is_told_apart_from_a_missing_line(self) -> None:
        # 省略と同じ全部と読むと、壊れた 1 行で作品の絵が残らず動く 黙って 1 にしても気付けない
        broken = _picture_group(1).replace("対象レイヤー数=1", "対象レイヤー数=?")
        items, missing = _items(
            parse_aup2(_text((0, FULL, (broken,)), (1, FULL, (_picture_group(1),))))
        )
        assert self._reaches(items) == [1, 1]
        assert missing == ["AviUtl の数として読めない値: グループ制御の対象レイヤー数"]

    def test_an_object_off_target_is_read(self) -> None:
        """印を捨てると、AviUtl2 で止めてあった物がグループと一緒に動く（gxt03）"""
        items, missing = _items(
            parse_aup2(_text((0, FULL, (_picture_group(0),)), (3, FULL, (SHAPE,)), off=(1,)))
        )
        assert [item.clip.group_target for item in items] == [True, False]
        assert not missing

    def test_the_mark_reaches_the_project(self) -> None:
        # 置く側でクリップを組み直すので、印を写し忘れると読み込んだ作品では動き出す
        document = parse_aup2(_text((0, FULL, (_picture_group(0),)), (1, FULL, (SHAPE,)), off=(1,)))
        project = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
        for command in map_exo(document.root.as_exo(), project, report=CompatibilityReport()):
            project = command.apply(project)
        clips = [clip for track in project.timeline.tracks for clip in track.clips]
        assert sorted(clip.group_target for clip in clips) == [False, True]

    def test_what_no_group_moves_is_not_marked(self) -> None:
        # 音やフィルタにまで印を付けると、絵も音も同じなのに 0.2.9 で開けない版になる
        items, _ = _items(
            parse_aup2(
                _text(
                    (0, FULL, ("音声ファイル\nファイル=a.wav", "音声再生")),
                    (1, FULL, ("部分フィルタ\nサイズ=100", "単色化\n強さ=100")),
                    off=(0, 1),
                )
            )
        )
        assert items
        assert all(item.clip.group_target for item in items)
        # 画像合成の中のグループの後ろにある音も同じ
        items, _ = _items(
            parse_aup2(
                _text(
                    (0, FULL, ("画像合成(オブジェクト)\n対象レイヤー数=0",)),
                    (1, FULL, (_picture_group(0),)),
                    (2, FULL, ("音声ファイル\nファイル=a.wav", "音声再生")),
                )
            )
        )
        assert items[-1].clip.group_target

    @pytest.mark.parametrize(("reach", "held"), [(0, True), (1, False)])
    def test_a_group_inside_a_composite_moves_nothing(self, reach: int, held: bool) -> None:
        """AviUtl2 の画像合成の中では、グループ制御は何も動かさなかった（gxt12〜gxt16）

        画像合成が届かない物には普通に効く（gxt17） 外し過ぎると動くはずの物が止まる
        """
        composite = f"画像合成(オブジェクト)\n対象レイヤー数={reach}"
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, FULL, (composite,)),
                    (1, FULL, (_picture_group(1),)),
                    (2, FULL, (SHAPE,)),
                )
            )
        )
        assert items[-1].clip.group_target is not held
        assert not missing

    @staticmethod
    def _moving(*blocks: tuple[str, ...], off: tuple[int, ...] = ()) -> tuple[list[int], list[str]]:
        """最後の物を動かすグループ（まとめた絵を介す物も）の順番と、記録"""
        document = parse_aup2(_text(*((n, FULL, block) for n, block in enumerate(blocks)), off=off))
        items, missing = _items(document)
        tracks = [Track(TrackKind.MIXED, str(n), (item.clip,)) for n, item in enumerate(items)]
        moving = moved_by(PictureWalk(tracks, tracks, 0, stands=stands_in_3d).stages(tracks[-1].id))
        return [n for n, item in enumerate(items) if item.clip.id in moving], missing

    @pytest.mark.parametrize(
        ("reach", "near", "off", "moving"),
        [
            # gxu01・gxu02・gxu03 合成の外の図形には、合成が届くグループの奥からの動きも届く
            (1, 0, (), [1, 2]),
            (2, 0, (), [1, 2]),
            (3, 0, (), [0]),
            # gxu07 奥のグループが手前のグループにだけ届く
            (2, 1, (), [1, 2]),
            # gxu08・gxu09 元のファイルで外した物はそのまま残す
            (2, 0, (2,), [2]),
            (2, 0, (1,), [1, 2]),
        ],
    )
    def test_a_group_half_inside_a_composite_passes_the_motion_on(
        self, reach: int, near: int, off: tuple[int, ...], moving: list[int]
    ) -> None:
        """合成の中のグループ自身まで対象から外すと、合成の外の図形が奥のグループの動きを失う"""
        found, missing = self._moving(
            (f"画像合成(オブジェクト)\n対象レイヤー数={reach}",),
            (_picture_group(near),),
            (_picture_group(0),),
            (SHAPE,),
            off=off,
        )
        assert found == moving
        assert not missing

    @pytest.mark.parametrize(
        ("reaches", "wanted"),
        [
            # gxu15・gxu24 手前のすべてを集める合成も、内の合成の届く先で終わる
            ((0, 1), (2, 1)),
            ((0, 1, 1), (3, 2, 1)),
            # gxu18・gxu25 内の合成までしか届かなくても、内の合成の集める物は入る
            ((1, 0), (0, 0)),
            ((1, 1), (2, 1)),
            # 届かない合成どうしは変えない
            ((1, None, 1), (1, 1)),
        ],
    )
    def test_nested_composites_end_together(
        self, reaches: tuple[int | None, ...], wanted: tuple[int, ...]
    ) -> None:
        """そろえないと、内の合成だけが絵を失って中の物が素のまま出るか、外の物まで集める"""
        blocks = [
            (SHAPE,) if reach is None else (f"画像合成(オブジェクト)\n対象レイヤー数={reach}",)
            for reach in reaches
        ]
        document = parse_aup2(
            _text(*((n, FULL, block) for n, block in enumerate([*blocks, (SHAPE,), (SHAPE,)])))
        )
        items, missing = _items(document)
        found = [
            item.clip.source.params[GROUP_LAYERS]
            for item in items
            if item.clip.is_group and item.clip.source
        ]
        assert tuple(found) == wanted
        assert not missing

    def test_a_nested_composite_for_a_moment_is_counted(self) -> None:
        # そろえると内の合成の無い間の絵まで変わる そのまま残して、違う理由を記録に出す
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, FULL, ("画像合成(オブジェクト)\n対象レイヤー数=0",)),
                    (1, (0, 9), ("画像合成(オブジェクト)\n対象レイヤー数=1",)),
                    (2, FULL, (SHAPE,)),
                )
            )
        )
        assert items[0].clip.source is not None
        assert items[0].clip.source.params[GROUP_LAYERS] == 0
        assert missing == ["入れ子の画像合成(オブジェクト)（内の合成の届く先が時刻で違う）"]

    @pytest.mark.parametrize(
        ("later", "reach", "counted"),
        [
            # 前半は 2 段まで、後半は 4 段まで 前半だけが外の合成の書かれた数と同じ
            ([(1, (15, 29), 3)], 2, True),
            # 全部の時間で同じ所まで届けば、2 つに分かれていてもそろえる
            ([(1, (15, 29), 1)], 2, False),
            # 切れ目から見える、さらに手前の合成
            ([(2, (15, 29), 3)], 2, True),
            # 切れ目があっても、書かれた数と同じなら違いは無い
            ([], 2, False),
        ],
    )
    def test_every_inner_composite_in_time_is_looked_at(
        self, later: list[tuple[int, tuple[int, int], int]], reach: int, counted: bool
    ) -> None:
        """1 つ目の内の合成だけで決めると、後半の違いを数えずに違う絵で読む（#679 の審査）"""
        blend = "画像合成(オブジェクト)\n対象レイヤー数="
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, FULL, (f"{blend}2",)),
                    (1, (0, 14), (f"{blend}1",)),
                    *((layer, span, (f"{blend}{layers}",)) for layer, span, layers in later),
                    (6, FULL, (SHAPE,)),
                )
            )
        )
        assert items[0].clip.source is not None
        assert items[0].clip.source.params[GROUP_LAYERS] == reach
        assert bool(missing) is counted

    @pytest.mark.parametrize("outside", [1, 3])
    def test_an_unsettled_reach_is_passed_outward(self, outside: int) -> None:
        """内の書かれた数を届く先と見て外を縮めると、後半にレイヤー 5・6 の物が外の絵から落ち、
        合成されずに素のまま出る 記録にも出ないので、理由が分からない（#679 の審査）"""
        blend = "画像合成(オブジェクト)\n対象レイヤー数="
        report = CompatibilityReport()
        document = parse_aup2(
            _text(
                *((layer, FULL, (f"{blend}0",)) for layer in range(outside)),
                (outside, FULL, (f"{blend}2",)),
                (outside + 1, (0, 14), (f"{blend}1",)),
                (outside + 1, (15, 29), (f"{blend}3",)),
                (outside + 3, FULL, (SHAPE,)),
                (outside + 4, FULL, (SHAPE,)),
            )
        )
        items = map_objects(document.root.as_exo(), RATE, report=report)
        assert self._reaches(items) == [*[0] * outside, 2, 1, 3]
        # 決められなかった合成ごとに数える 1 件にまとめると、直す所が 1 つに見える
        assert dict(report.missing) == {
            "入れ子の画像合成(オブジェクト)（内の合成の届く先が時刻で違う）": outside + 1
        }

    def test_a_moving_reach_inside_leaves_the_outer_composite(self) -> None:
        # 内の届く先は動く数の先頭の値で止めて写す それを本当の届く先と見て外を縮めると、
        # 動いた先の物が外の絵から落ちる
        blend = "画像合成(オブジェクト)\n対象レイヤー数="
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, FULL, (f"{blend}0",)),
                    (1, FULL, (f"{blend}1,4,直線移動,0",)),
                    (2, FULL, (SHAPE,)),
                    (4, FULL, (SHAPE,)),
                )
            )
        )
        assert self._reaches(items) == [0, 1]
        assert "入れ子の画像合成(オブジェクト)（内の合成の届く先が時刻で違う）" in missing

    def test_marks_match_the_plain_definition(self) -> None:
        """絞り方を間違えると、合成の中の物が動き出すか、外の物まで止まる 読み込みは止まらず、
        絵だけが変わるので、乱数の並びで全部の組を比べた答えと突き合わせる"""
        line = "画像合成(オブジェクト)の中のグループ制御（合成が時間の一部だけ 中の動きを止めない）"
        names = [COMPOSITE, COMPOSITE, GROUP_CONTROL, GROUP_CONTROL, "図形", "図形", "カメラ制御"]
        random = Random(679)
        marked = partly = filmed = 0
        for _ in range(600):
            objects = []
            for index in range(random.randint(4, 16)):
                start = random.randint(0, 20)
                end = start + random.randint(0, 25)
                name = random.choice(names)
                params = {REACH_KEY: str(random.randint(0, 4))}
                objects.append(
                    ExoObject(
                        index=index,
                        layer=random.randint(0, 8),
                        start=start,
                        end=end,
                        group_target=random.random() < 0.8,
                        entries=(ExoEntry(name, params, generation=2),),
                    )
                )
            hidden = frozenset(random.sample(range(9), random.randint(0, 2)))
            shown = [obj for obj in objects if obj.layer not in hidden]

            def holds(outer: ExoObject, inner: ExoObject) -> bool:
                reach, distance = int(outer.entries[0].params[REACH_KEY]), inner.layer - outer.layer
                return (
                    distance > 0
                    and (reach == 0 or distance <= reach)
                    and outer.start <= inner.end
                    and inner.start <= outer.end
                )

            composites = [obj for obj in shown if obj.entries[0].name == COMPOSITE]
            groups = [obj for obj in shown if obj.entries[0].name == GROUP_CONTROL]
            expected, uneven = set(), False
            for obj in shown:
                if not obj.group_target or obj in groups:
                    continue
                for composite in composites:
                    if holds(composite, obj) and any(
                        composite.layer < group.layer
                        and holds(group, obj)
                        and group.start <= composite.end
                        and composite.start <= group.end
                        and max(composite.start, group.start, obj.start)
                        <= min(composite.end, group.end, obj.end)
                        for group in groups
                    ):
                        if composite.start <= obj.start and obj.end <= composite.end:
                            expected.add((max(1, obj.layer), obj.start))
                        else:
                            uneven = True
            cameras = [obj for obj in shown if obj.entries[0].name == "カメラ制御"]
            camera = any(holds(composite, obj) for composite in composites for obj in cameras)
            report = CompatibilityReport()
            assert still_in_composites(objects, report, hidden) == expected
            assert (line in report.missing) is uneven
            assert any("中のカメラ制御" in told for told in report.missing) is camera
            marked, partly, filmed = marked + bool(expected), partly + uneven, filmed + camera
        # 何も当たらない並びばかりなら、比べたことにならない
        assert min(marked, partly, filmed) > 50

    def test_a_group_that_comes_last_still_marks(self) -> None:
        # 時間の頭だけを見て手前のグループを決めると、後から始まるグループが合成の中の物を動かす
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, (0, 4), (_picture_group(0),)),
                    (1, FULL, ("画像合成(オブジェクト)\n対象レイヤー数=0",)),
                    (2, (10, 29), (_picture_group(0),)),
                    (3, FULL, (SHAPE,)),
                )
            )
        )
        assert not items[-1].clip.group_target
        assert not missing

    @pytest.mark.parametrize("near", [True, False])
    def test_many_composites_do_not_multiply_the_groups(self, near: bool) -> None:
        """物と合成の組ごとに全部のグループを見ると、100 個ずつで 100 万回になり、数百個ずつの
        作品は読み込みが数秒止まる 時間は機械で揺れるので、レイヤーの番号を読んだ回数で見る"""
        count = 100
        asked = 0

        class Counted(ExoObject):
            def __getattribute__(self, name: str) -> object:
                nonlocal asked
                asked += name == "layer"
                return super().__getattribute__(name)

        def made(layer: int, start: int, end: int, name: str, reach: int) -> ExoObject:
            entry = ExoEntry(name, {REACH_KEY: str(reach)}, generation=2)
            return Counted(index=0, layer=layer, start=start, end=end, entries=(entry,))

        # グループ制御が図形より手前にある並びと、間にあっても対象レイヤー数が足りない並び
        layers = range(2, 2 + count) if near else range(500, 500 + count)
        objects = [
            *(made(1, at * 10, at * 10 + 9, COMPOSITE, 0) for at in range(count)),
            *(made(layer, 0, count * 10, GROUP_CONTROL, 1) for layer in layers),
            *(made(200 + at, 0, count * 10, "図形", 0) for at in range(count)),
        ]
        still_in_composites(objects, CompatibilityReport())
        assert asked <= 20 * count * count

    @pytest.mark.parametrize(("reach", "counted"), [(0, True), (1, True), (None, False)])
    def test_a_camera_inside_a_composite_is_counted(self, reach: int | None, counted: bool) -> None:
        """AviUtl2 は中のカメラで外の物だけを撮った（gxu20・gxu27） 黙って読むと、向きの違う
        絵になった理由が分からない 合成の届かないカメラまで数えると、直せない物として出る"""
        blend = "画像合成(オブジェクト)\n対象レイヤー数="
        blocks = [("カメラ制御",), (SHAPE,)]
        blocks = [(f"{blend}{reach}",), *blocks] if reach is not None else [*blocks, (f"{blend}0",)]
        _, missing = self._moving(*blocks)
        assert any("中のカメラ制御" in line for line in missing) is counted

    def test_a_composite_for_a_moment_is_counted(self) -> None:
        # 黙って外すと、合成の無い間も止まる 外さずに残す分は、違う理由を記録に出す
        items, missing = _items(
            parse_aup2(
                _text(
                    (0, (0, 9), ("画像合成(オブジェクト)\n対象レイヤー数=0",)),
                    (1, FULL, (_picture_group(1),)),
                    (2, FULL, (SHAPE,)),
                )
            )
        )
        assert items[-1].clip.group_target
        assert missing == [
            "画像合成(オブジェクト)の中のグループ制御（合成が時間の一部だけ 中の動きを止めない）"
        ]

    def test_a_composite_without_the_line_takes_everything(self) -> None:
        # 1 と読むと、2 本目からの絵が重ねた 1 枚の外に残る（oic00）
        items, _ = _items(
            parse_aup2(_text((0, FULL, ("画像合成(オブジェクト)",)), (1, FULL, (SHAPE,))))
        )
        assert self._reaches(items) == [0]

    @pytest.mark.parametrize("line", ["1,1,直線移動,8|obj.frame", "1,1,移動量指定,4"])
    def test_a_reach_that_only_looks_still_is_not_widened(self, line: str) -> None:
        """並んだ値が同じでも動く数を固定と見て広げると、行が数だけに書き換わり、動きを止めた
        記録が消える 記録は 1 つだけで置いた時と同じでなければならない"""
        outer = _picture_group(1).replace("対象レイヤー数=1", f"対象レイヤー数={line}")
        told = "グループ制御の対象レイヤー数が動く（最初の値で止める）"
        _, alone = _items(parse_aup2(_text((0, FULL, (outer,)))))
        items, nested = _items(
            parse_aup2(_text((0, FULL, (outer,)), (1, FULL, (_picture_group(1),))))
        )
        assert alone == nested == [told]
        assert self._reaches(items) == [1, 1]

    @pytest.mark.parametrize("line", ["1,1,直線移動,8|obj.frame", "1,2,直線移動,0"])
    def test_a_moving_reach_still_leaves_out_the_object(self, line: str) -> None:
        # 広げないグループも先頭の値の分は動かす そこで印を落とすと、外したはずの物が動く
        group = _picture_group(1).replace("対象レイヤー数=1", f"対象レイヤー数={line}")
        items, _ = _items(parse_aup2(_text((0, FULL, (group,)), (1, FULL, (SHAPE,)), off=(1,))))
        assert not items[-1].clip.group_target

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


def test_a_template_fades_by_the_rate_of_the_project(tmp_path: Path) -> None:
    """30fps と決めて読むと、60fps の作品へ置いたエイリアスのフェードが半分の時間で上がる

    AviUtl2 は同じ .object を 30fps と 60fps のどちらの作品へ置いても 30 フレームのまま、
    フェードは 0.50 秒のままで保存した（2026-12-29 v2.1.6a）
    """
    from sashimono.compat.catalog import TemplateEntry

    fade = "音量フェード\nイン=0.50\nアウト=0.00"
    text = _text((1, FULL, (_group(), fade)), (2, (10, 29), (SOUND, _play())))
    path = tmp_path / "フェード.object"
    path.write_text(text.removeprefix(HEAD), encoding="utf-8")
    entry = TemplateEntry(name="フェード", path=path)
    for rate, frames in ((30, 15), (60, 30)):
        (item,) = entry.load(report=CompatibilityReport(), rate=FrameRate(rate))
        assert (item.clip.timeline_start, item.clip.duration) == (10, 20)
        assert _levels(item.clip)[0, 0] == pytest.approx(10.5 / frames, abs=1e-3)


def _drawn_shape(size: int) -> tuple[str, str]:
    return f"図形\n図形の種類=円\nサイズ={size}", "標準描画\nX=0.00\nY=0.00\nZ=0.00"


def _alias(tmp_path: Path, *objects: tuple[int, tuple[int, int], tuple[str, ...]]) -> Path:
    """物を複数選んで保存した .object の書き方（番号の節・0 始まりのレイヤー・全体設定なし）"""
    path = tmp_path / "複数.object"
    path.write_text(_text(*objects).removeprefix(HEAD), encoding="utf-8")
    return path


def _landed(path: Path, way: str, mode: str) -> tuple[list[tuple[int, int, str]], Project]:
    """置いた物の（トラックの番号, 開始, 中身の種類）と、置いた後の作品"""
    from sashimono.compat.catalog import TemplateEntry

    project = Project.create(
        ProjectSettings(width=160, height=90, frame_rate=RATE, layer_mode=mode)
    )
    commands: tuple[Command, ...]
    if way == "棚":
        objects = TemplateEntry(name="複数", path=path).load(rate=RATE)
        commands = template_placement(objects, project, 0, lambda _: None).commands
    else:
        commands = tuple(exo_commands(load_exo(path), path, project, lambda _: None)[1])
    for command in commands:
        project = command.apply(project)
    kinds = (TrackKind.MIXED, TrackKind.VIDEO)
    tracks = [track for track in project.timeline.tracks if track.kind in kinds]
    return [
        (number, clip.timeline_start, clip.source.kind if clip.source is not None else "")
        for number, track in enumerate(tracks, start=1)
        for clip in track.clips
    ], project


@pytest.mark.parametrize("mode", [LayerMode.MIXED, LayerMode.SEPARATED])
@pytest.mark.parametrize("way", ["棚", "取り込み"])
@pytest.mark.parametrize("layers", [(0, 1), (2, 4)])
def test_an_alias_of_several_objects_keeps_its_layers(
    layers: tuple[int, int], way: str, mode: str, tmp_path: Path
) -> None:
    """0 始まりのまま読むと、1・2 本目の物が同じレイヤーに重なって置く所で断られ、
    3・5 本目の物は 1 本ずつ奥へずれる"""
    path = _alias(tmp_path, *((layer, FULL, _drawn_shape(50 + 20 * layer)) for layer in layers))
    landed, _ = _landed(path, way, mode)
    assert [number for number, _, _ in landed] == [layer + 1 for layer in layers]


@pytest.mark.parametrize("way", ["棚", "取り込み"])
def test_a_group_in_an_alias_reaches_the_next_layer(way: str, tmp_path: Path) -> None:
    """グループ制御と受け持つ物が同じレイヤーになると、置けないか、グループが何も動かさない"""
    path = _alias(tmp_path, (0, FULL, (_picture_group(1),)), (1, FULL, _drawn_shape(50)))
    landed, _ = _landed(path, way, LayerMode.MIXED)
    assert [number for number, _, _ in landed] == [1, 2]
    assert landed[0][2] != landed[1][2]


def test_a_sound_group_in_an_alias_turns_the_next_layer_down(tmp_path: Path) -> None:
    """音のグループは読むときに受け持つ物へ写すので、レイヤーが重なると黙って元の大きさで鳴る"""
    path = _alias(tmp_path, (0, FULL, (_group("50", layers=1),)), (1, FULL, (SOUND, _play())))
    (item,) = map_objects(load_exo(path), RATE, report=CompatibilityReport())
    assert item.layer == 2
    assert _levels(item.clip)[0, 0] == 0.5


@pytest.mark.parametrize(
    ("text", "layer"),
    [
        ("[Object]\nframe=0,29\n[Object.0]\neffect.name=図形\n", 1),
        ("[0]\nlayer=3\nframe=0,29\n[0.0]\neffect.name=図形\n", 3),
        (
            "[exedit]\nwidth=160\n[0]\nlayer=1\n[0.0]\n_name=図形\n[1]\nlayer=2\n[1.0]\n_name=図形\n",
            1,
        ),
    ],
)
def test_other_files_keep_their_layer_numbers(text: str, layer: int) -> None:
    """1 つだけのエイリアスと AviUtl1 の .exo（1 始まり）まで 1 を足すと、今まで正しく
    置けていた物が 1 本手前へずれる"""
    assert parse_exo(text).objects[0].layer == layer


def test_a_shifted_layer_past_the_limit_is_refused() -> None:
    """足した後の番号を見ないと、上限を 1 つ越えた番号が通り、その数だけトラックを作りに行く"""
    text = _text((0, FULL, _drawn_shape(50)), (LAYER_LIMIT, FULL, _drawn_shape(50)))
    with pytest.raises(ExoParseError, match="大きすぎる"):
        parse_exo(text.removeprefix(HEAD))


def test_an_object_that_is_not_placed_leaves_its_points() -> None:
    """結べないシーンの動きが枠を使ったままだと、置く物の回る動きまで先頭の値で止まる"""
    spin = "標準描画\nX=0,100,反復移動,0|3\nY=0.00\nZ=0.00"
    text = _text((0, FULL, ("シーン\nシーン=9", spin)), (1, FULL, (_drawn_shape(50)[0], spin)))
    project = Project.create(ProjectSettings(width=160, height=90, frame_rate=RATE))
    with bake_budget(30) as tally:
        commands = map_exo(parse_aup2(text).root.as_exo(), project, report=CompatibilityReport())
    (clip,) = [command.clip for command in commands if isinstance(command, AddClip)]
    (transform,) = (effect for effect in clip.effects if effect.kind == "transform")
    moved = transform.params["pos_x"]
    assert isinstance(moved, AnimatedValue) and moved.is_animated
    assert tally.stopped == 0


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


@pytest.mark.parametrize(("fade", "manner"), [("0.30", "aviutl"), ("0.00", "native")])
def test_only_a_fade_that_goes_out_takes_the_aviutl_manner(fade: str, manner: str) -> None:
    """消えるフェードを標準で写すと最後の 1 フレームに音が残る 消さない物まで AviUtl2 の
    効き方にすると、同じ音なのに 0.2.9 で開けない版になる"""
    body = f"音量フェード\nイン=0.20\nアウト={fade}"
    (item,), missing = _items(
        parse_aup2(_text((0, FULL, ("音声ファイル\nファイル=a.wav", body, "音声再生"))))
    )
    assert not missing
    (effect,) = (e for e in item.clip.effects if e.kind == "audio_fade")
    assert effect.params["manner"] == manner
