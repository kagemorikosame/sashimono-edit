"""AviUtl2 の本体の中身のうち、新しい生成物や置き方が要った物を読む（#595）

項目の名前と既定値は AviUtl2（v2.1.6a）が保存した .aup2 から取った 値の写し方は
AviUtl2 に描かせた絵を測って決めた（``tools/aviutl_generator_probes.py``）
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Mapping
from dataclasses import replace

import numpy as np
import pytest
from PySide6.QtGui import QImage, QPainter

from sashimono.compat.aviutl.exo import parse_exo
from sashimono.compat.aviutl.mapping import _most_particles, _shape_reach, map_object
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    Interpolation,
    Keyframe,
    ParamValue,
)
from sashimono.core.model.timeline import GROUP_LAYERS
from sashimono.core.timebase import FrameRate
from sashimono.effects import ParamInput, particle_output, registry
from sashimono.effects.definition import QuadMoment
from sashimono.effects.particle_output import PARTICLE_OUTPUT
from sashimono.effects.scenery import VIGNETTE
from sashimono.effects.sources import FILTER, GROUP, SHAPE
from sashimono.effects.spec import SelectSpec
from sashimono.engine.sources import _draw_shape

RATE = FrameRate(60)


def _map(
    *blocks: str, frames: str = "0,59", generation: int = 2
) -> tuple[Clip | None, CompatibilityReport]:
    """``blocks`` を積んだ 1 つのオブジェクト 各要素は ``名前\\n項目=値`` の形

    ``generation=1`` は同じ中身を AviUtl1 の物として読む
    """
    lines = ["[Object]", f"frame={frames}"]
    for index, block in enumerate(blocks):
        name, _, body = block.partition("\n")
        lines.append(f"[Object.{index}]")
        lines.append(f"effect.name={name}")
        lines.extend(line for line in body.splitlines() if line)
    report = CompatibilityReport()
    parsed = parse_exo("\n".join(lines) + "\n").objects[0]
    entries = tuple(replace(entry, generation=generation) for entry in parsed.entries)
    item = map_object(replace(parsed, entries=entries), RATE, report=report)
    return (item.clip if item is not None else None), report


def _value(params: Mapping[str, object], name: str) -> float:
    value = params[name]
    assert isinstance(value, AnimatedValue)
    return value.static


DRAW = "標準描画\nX=0.00\nY=0.00\n拡大率=100.000\n透明度=0.00\n合成モード=通常"


class TestScenery:
    def test_snow_keeps_its_values_under_new_names(self) -> None:
        """項目の名前の付け替えを落とすと、個数も大きさも既定のままの雪になる"""
        clip, report = _map(
            "雪\n個数=200.0\n速度=30.0\n方向=0.0\nゆらぎ幅=2.0\nゆらぎ速度=2.0\n奥行き=15.0\n"
            "サイズ=30.0\n色=ff0000\n形状=円\n単一オブジェクト化=0",
            DRAW,
        )
        assert clip is not None and clip.source is not None
        assert clip.source.kind == "snow"
        assert _value(clip.source.params, "count") == 200.0
        assert _value(clip.source.params, "size") == 30.0
        assert clip.source.params["color"] == (1.0, 0.0, 0.0, 1.0)
        assert not report.missing

    def test_lens_flare_turns_the_direction_upward(self) -> None:
        # AviUtl2 の方向 Y は下が正 こちらは上が正
        clip, report = _map("レンズフレア\n方向X=350.0\n方向Y=300.0", DRAW)
        assert clip is not None and clip.source is not None
        assert _value(clip.source.params, "direction_x") == 350.0
        assert _value(clip.source.params, "direction_y") == -300.0
        assert not report.missing

    @pytest.mark.parametrize("name", ["雲", "水面"])
    def test_the_position_is_kept(self, name: str) -> None:
        """位置補正 を落とすと、地平線と水平線がどの作品でも同じ高さになる"""
        clip, report = _map(f"{name}\n位置補正=60.0", DRAW)
        assert clip is not None and clip.source is not None
        assert _value(clip.source.params, "position") == 60.0
        assert not report.missing

    @pytest.mark.parametrize(
        ("written", "shape"),
        [("四角形", "square"), ("三角形", "triangle"), ("六角形", "hexagon"), ("星型", "star")],
    )
    def test_grain_and_halo_shapes(self, written: str, shape: str) -> None:
        """形を落とすと、四角い紙吹雪も丸い雪になる"""
        clip, report = _map(f"雪\n形状={written}", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.params["shape"] == shape
        assert not report.missing
        clip, report = _map(f"レンズフレア\n形状={written}", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.params["halo_shape"] == shape
        assert not report.missing

    def test_an_unknown_shape_is_counted(self) -> None:
        """知らない名前を黙って円にすると、違う形で描いたのに気付けない"""
        clip, report = _map("雪\n形状=ハート", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.params["shape"] == "circle"
        assert "雪の形状: ハート" in report.missing

    @pytest.mark.parametrize("name", ["雪", "雨"])
    def test_grains_are_scaled_one_by_one(self, name: str) -> None:
        """変形で縮めると、画面いっぱいの雪が真ん中の四角に縮む 粒の大きさへ移せば散らばりは残る"""
        draw = DRAW.replace("拡大率=100.000", "拡大率=50.000") + "\nZ軸回転=30.00"
        clip, report = _map(f"{name}\n単一オブジェクト化=0", draw)
        assert clip is not None and clip.source is not None
        assert _value(clip.source.params, "each_scale") == 50.0
        assert _value(clip.source.params, "each_angle") == 30.0
        assert not [effect for effect in clip.effects if effect.kind == "transform"]
        assert not report.missing

    def test_a_single_object_is_scaled_as_a_picture(self) -> None:
        """単一オブジェクト化 を入れた雪まで粒ごとに縮めると、散らばりの幅が AviUtl2 と違う"""
        draw = DRAW.replace("拡大率=100.000", "拡大率=50.000")
        clip, report = _map("雪\n単一オブジェクト化=1", draw)
        assert clip is not None and clip.source is not None
        assert _value(clip.source.params, "each_scale") == 100.0
        (placed,) = (effect for effect in clip.effects if effect.kind == "transform")
        assert _value(placed.params, "scale") == 50.0
        assert not report.missing

    @pytest.mark.parametrize(
        ("name", "scale"),
        [
            ("雪", "2000.000"),
            ("雪", "50.000,2000.000,直線移動,0"),
            ("雨", "50.000,100.000,直線移動,0"),
        ],
    )
    def test_grains_we_cannot_scale_are_counted(self, name: str, scale: str) -> None:
        """粒の欄の範囲の外と、雨の動く拡大率（升目が変わって筋が跳ぶ）は描けない 黙ると違いに
        気付けない"""
        _, report = _map(
            f"{name}\n単一オブジェクト化=0", DRAW.replace("拡大率=100.000", f"拡大率={scale}")
        )
        assert report.missing

    def test_lens_flare_parts(self) -> None:
        """1 つでも落とすと、輪の数や光輪の大きさが既定のままのレンズフレアになる"""
        clip, report = _map(
            "レンズフレア\n光芒拡大率=2.0\n虹輪開閉率=1.5\n虹輪数=3\n形状角度=45.00\n"
            "光輪ｽｸﾘｰﾝ合成=1",
            DRAW,
        )
        assert clip is not None and clip.source is not None
        params = clip.source.params
        assert params["manner"] == "aviutl"
        assert params["halo_screen"] is True
        names = ("ray_scale", "ring_open", "ring_count", "halo_angle")
        assert [_value(params, name) for name in names] == [2.0, 1.5, 3.0, 45.0]
        assert not report.missing

    @pytest.mark.parametrize(
        ("name", "generation"), [("フレア", 2), ("レンズフレア", 2), ("フレア", 1)]
    )
    def test_filters_do_not_reach_the_light(self, name: str, generation: int) -> None:
        """AviUtl2 の光は積んだフィルタを受けない 効かせると、AviUtl2 で明るい光が消えたり
        色が変わったりする 測っていない AviUtl1 の物は前の読み方のまま"""
        filters = ("透明度\n透明度=50.00", "単色化\n強さ=100.0")
        clip, report = _map(name, *filters, f"{DRAW}\nX=100.00", generation=generation)
        assert clip is not None
        loose = [effect.enabled for effect in clip.effects if not effect.fixed]
        assert loose == [generation == 1] * 2
        assert [effect.enabled for effect in clip.effects if effect.fixed] == [True]
        assert not any("モーションブラー" in line for line in report.missing)

    def test_a_motion_blur_on_the_light_is_reported(self) -> None:
        """これだけは光を明るくした 黙って読むと、暗くなった理由が分からない"""
        _, report = _map("フレア", "モーションブラー\n間隔=1.00\n分解能=10", DRAW)
        assert any("モーションブラー" in line for line in report.missing)

    @pytest.mark.parametrize("name", ["フレア", "レンズフレア"])
    def test_lights_are_added_to_the_picture_below(self, name: str) -> None:
        """光を普通に重ねると、明るい絵の上で周りが暗くなる 選んだ合成モードは変えない"""
        clip, _ = _map(name, DRAW)
        assert clip is not None and clip.blend_mode == "add"
        clip, _ = _map(name, DRAW.replace("合成モード=通常", "合成モード=乗算"))
        assert clip is not None and clip.blend_mode == "multiply"
        clip, _ = _map("雪", DRAW)
        assert clip is not None and clip.blend_mode == "normal"

    @pytest.mark.parametrize(
        ("name", "item", "value"),
        [
            ("雪", "形状", "四角形"),
            ("雪", "単一オブジェクト化", "1"),
            ("雨", "単一オブジェクト化", "1"),
            ("雲", "位置補正", "60"),
            ("水面", "位置補正", "60"),
            ("レンズフレア", "光芒拡大率", "4"),
            ("レンズフレア", "虹輪開閉率", "4"),
            ("レンズフレア", "虹輪数", "3"),
            ("レンズフレア", "形状角度", "0"),
            ("レンズフレア", "形状", "四角形"),
            ("レンズフレア", "光輪ｽｸﾘｰﾝ合成", "1"),
        ],
    )
    def test_aviutl1_scenery_keeps_the_previous_look(
        self, name: str, item: str, value: str
    ) -> None:
        """AviUtl1 の物は測っていない AviUtl2 の決まりを当てると、.exo の絵が開き直すだけで変わる
        写さない項目は、動かした時に数えないと違いに気付けない"""
        draw = DRAW.replace("拡大率=100.000", "拡大率=50.000")
        plain, report = _map(name, draw, generation=1)
        assert plain is not None and plain.source is not None and not report.missing
        assert plain.blend_mode == "normal"
        assert plain.source.params.get("manner", "native") == "native"
        (placed,) = (effect for effect in plain.effects if effect.kind == "transform")
        assert _value(placed.params, "scale") == 50.0
        moved, report = _map(f"{name}\n{item}={value}", draw, generation=1)
        assert moved is not None and moved.source == plain.source
        assert report.missing == {f"{name}の項目: {item}": 1}

    @pytest.mark.parametrize("name", ["雪", "雨", "雲", "水面", "フレア", "レンズフレア"])
    def test_a_reference_formula_is_told(self, name: str) -> None:
        # 値の並びが同じだけで止まった数と見ると、止めたことが残らない
        _, report = _map(f"{name}\nサイズ=9,9,直線移動,8|obj.frame\n速度=9,9,直線移動,8|a", DRAW)
        assert [line for line in report.missing if "参照式" in line]

    def test_scanlines(self) -> None:
        """走査線を読めないと、AviUtl2 の作品の線が消える"""
        clip, report = _map("走査線\n濃さ=40.0\nライン幅=6.0\n間隔補正=0.0\n色=000000", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.kind == "scanlines"
        assert _value(clip.source.params, "line_width") == 6.0
        assert not report.missing


class TestVignette:
    def test_it_is_a_filter_over_the_picture_below(self) -> None:
        """フィルタにしないと、周辺の暗さが自分の透明な絵に掛かって何も出ない"""
        clip, report = _map(
            "周辺ボケ光量\nボケ=60.0\n光量=0.0\n半径=50.0\n境界=50.0\n光の強さ=8.0\n"
            "色ずれ量=0.0\n縦横比補正=1",
            DRAW,
        )
        assert clip is not None and clip.source is not None
        assert clip.source.kind == FILTER.kind
        (effect,) = (effect for effect in clip.effects if effect.kind == VIGNETTE)
        assert _value(effect.params, "light") == 0.0
        assert _value(effect.params, "radius") == 50.0
        assert effect.params["aspect"] is True
        assert not report.missing

    def test_the_light_strength_is_kept(self) -> None:
        """光の強さ を落とすと、点の光が円に広がらず、ただのぼけになる"""
        clip, report = _map("周辺ボケ光量\n光の強さ=30.0", DRAW)
        assert clip is not None
        (effect,) = (effect for effect in clip.effects if effect.kind == VIGNETTE)
        assert effect.params["manner"] == "aviutl"
        assert _value(effect.params, "light_power") == 30.0
        assert not report.missing

    def test_an_aviutl1_vignette_keeps_the_previous_look(self) -> None:
        """AviUtl1 の物は測っていない 新しい効き方を当てると、今まで読めた .exo の絵が変わる"""
        clip, report = _map("周辺ボケ光量\n光の強さ=30.0", DRAW, generation=1)
        assert clip is not None
        (effect,) = (effect for effect in clip.effects if effect.kind == VIGNETTE)
        assert effect.params["manner"] == "native"
        assert "周辺ボケ光量の項目: 光の強さ" in report.missing


class TestPlacements:
    def test_particle_output_turns_the_square_into_particles(self) -> None:
        """項目を取り違えると違う動きになる X を変形へ渡すと、放った粒まで一緒に動く"""
        clip, report = _map(
            "図形\n図形の種類=四角形\nサイズ=40\n色=ffffff",
            "パーティクル出力\nX=100.00\nY=50.00\nZ=30.00\n出力頻度=20.0\n出力速度=400.0\n"
            "加速度=10.0\n出力方向=90.00\n拡散角度=30.00\n透過率=5.00\n透過速度=6.00\n"
            "拡大率=100.000\n拡大速度=7.000\n回転角=8.00\n回転速度=0.50\n重力=9.00\n"
            "生存時間=2.0\n出力終了調整=0.5\n合成モード=加算\n"
            "移動範囲の座標からランダムに出力=1\n出力方向の基準を移動方向にする=1\n"
            "回転角の基準を移動方向にする=1\n3Dランダム回転=1",
        )
        assert clip is not None
        (particles,) = clip.effects
        assert particles.kind == PARTICLE_OUTPUT
        params = particles.params
        numbers = {
            "rate": 20.0,
            "speed": 400.0,
            "acceleration": 10.0,
            "emit_angle": 90.0,
            "spread": 30.0,
            "gravity": 9.0,
            "lifetime": 2.0,
            "stop_before": 0.5,
            "emitter_x": 100.0,
            # AviUtl2 の Y は下が正 こちらは上が正
            "emitter_y": -50.0,
            "emitter_z": 30.0,
            "size": 100.0,
            "growth": 7.0,
            "rotation": 8.0,
            # 回転速度 は 1 秒の回転の数
            "spin": 180.0,
            "transparency": 5.0,
            "fade_speed": 6.0,
        }
        assert {name: _value(params, name) for name in numbers} == numbers
        for name in ("random_place", "follow_direction", "follow_rotation", "tumble"):
            assert params[name] is True
        # 合成モード は粒どうしではなく、重ね終えた絵が下へ混ざるときに効いた（xpt_blend）
        assert clip.blend_mode == "add"
        assert not report.missing

    def test_the_spin_is_held_inside_ten_turns(self) -> None:
        """範囲の外の回転速度を通すと、AviUtl2 では 1 秒 10 回転の粒が 90 回転で回る"""
        clip, _ = _map("図形\nサイズ=40", "パーティクル出力\n回転速度=-90.0,45.0,直線移動,0")
        assert clip is not None
        spin = clip.effects[0].params["spin"]
        assert isinstance(spin, AnimatedValue)
        assert (spin.at(0), spin.at(59)) == (-3600.0, 3600.0)

    def test_two_outputs_do_not_share_their_random_numbers(self) -> None:
        """種を固定すると、並べた 2 つの放つ所から同じ形に粒が散る"""
        seeds = set()
        for frames in ("0,59", "10,69"):
            clip, _ = _map("図形\nサイズ=40", "パーティクル出力", frames=frames)
            assert clip is not None
            seeds.add(_value(clip.effects[0].params, "seed"))
        assert len(seeds) == 2

    def test_too_many_measured_particles_are_counted(self) -> None:
        """描く側は 4096 粒までしか重ねない 黙って通すと古い粒が消えたのに気付けない"""
        many = "パーティクル出力\n出力頻度=1000.0\n"
        for body in (
            "出力速度=100.0",
            # 置いて行く粒・途中で止まる粒・ブレーキ・重力で戻る粒・途中から消えなくなる粒
            "出力速度=0.0",
            "出力速度=2000.0,0.0,直線移動,0",
            "出力速度=2000.0\n加速度=-100.0",
            "出力速度=2000.0\n重力=100.00",
            "出力速度=100.0\n生存時間=1.0,0.0,直線移動,0",
        ):
            _, report = _map("図形\nサイズ=40", many + body, frames="0,599")
            assert any("同時に居る粒の数" in line for line in report.missing), body

    def test_a_particle_that_never_leaves_is_counted(self) -> None:
        """速さだけで画面を出る時を見積もると、その場に残る粒が上限を越えても記録が出ない"""
        for body in (
            # 放つ所が止まっているので、動く向きに合わせる粒はその場に残る
            "出力方向の基準を移動方向にする=1\n出力速度=2000.0",
            # 放つ向きの加速度と重力が打ち消し合う（向き 180 は上）
            "出力方向=180.00\n拡散角度=0.00\n出力速度=0.0\n加速度=400.0\n重力=400.00",
        ):
            _, report = _map(
                "図形\nサイズ=40", f"パーティクル出力\n出力頻度=1000.0\n{body}", frames="0,599"
            )
            assert any("同時に居る粒の数" in line for line in report.missing), body

    def test_the_first_and_the_last_particle_are_counted(self) -> None:
        """1024 個 x 4 秒は 4096 だが、粒 0 と寿命ちょうどの粒も居るので 4097 粒になる"""
        body = "パーティクル出力\n出力速度=0.0\n生存時間=4.00\n出力頻度="
        _, over = _map("図形\nサイズ=40", f"{body}1024.0", frames="0,599")
        assert any("同時に居る粒の数" in line for line in over.missing)
        # 1 秒 1023 個なら 4093 粒 数え過ぎると、描けている作品まで記録に出る
        _, under = _map("図形\nサイズ=40", f"{body}1023.0", frames="0,599")
        assert not any("同時に居る粒の数" in line for line in under.missing)

    def test_particles_that_leave_the_screen_are_not_counted_for_ever(self) -> None:
        """画面の外へ出たまま戻らない粒まで数えると、ありふれた噴水が描けない物として出る"""
        fast = "パーティクル出力\n出力頻度=200.0\n出力速度=2000.0"
        _, report = _map("図形\nサイズ=40", fast, frames="0,3599")
        assert not any("同時に居る粒の数" in line for line in report.missing)

    def test_no_cut_goes_without_a_note(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """描く側が実際に数えた粒と比べる 見積もりが下回ると、古い粒が記録も無く消える"""
        monkeypatch.setattr(particle_output, "MAX_DRAWN", 10**9)
        chooser = random.Random(674)

        def pick(*choices: float) -> ParamInput:
            """止まった値か、2 点か 3 点で動く値 行き過ぎる曲線も混ぜる"""
            if chooser.random() < 0.65:
                return chooser.choice(choices)
            points = (chooser.random(), chooser.uniform(-1, 2), chooser.random(), 1.5)
            shape = chooser.choice((Interpolation.LINEAR, Interpolation.BEZIER, Interpolation.HOLD))
            frames = sorted(chooser.sample(range(600), chooser.randint(2, 3)))
            return AnimatedValue(
                keyframes=tuple(Keyframe(f, chooser.choice(choices), shape, points) for f in frames)
            )

        cut = shortened = 0
        for number in range(1000):
            # 終わりの 200 組は、桁の端の値も混ぜる 引き算で桁が落ちると 0 秒で画面から出たと
            # 見積もり、4096 を越えた記録が漏れる
            ends = (1e-18, -1e-18, 1e-9, 5e-324, 1e7) if number >= 400 else ()
            values: dict[str, ParamInput] = {
                "rate": pick(200.0, 700.0, 1024.0, 2000.0),
                "speed": pick(0.0, 100.0, 2000.0, 6000.0, -3000.0, *ends),
                "acceleration": pick(0.0, 0.0, 400.0, -400.0, 3000.0, *ends),
                "gravity": pick(0.0, 0.0, 400.0, -400.0, 5000.0, *ends),
                "lifetime": pick(0.0, 0.0, 2.0, 4.0, 8.0),
                "stop_before": chooser.choice((0.0, 0.0, 3.0, 20.0)),
                "emit_angle": pick(0.0, 90.0, 180.0),
                "spread": chooser.choice((0.0, 30.0, 360.0)),
                "size": pick(20.0, 100.0, 400.0),
                "growth": chooser.choice((0.0, 0.0, -10.0, 50.0)),
                "emitter_x": pick(0.0, 300.0, -900.0),
                "emitter_y": pick(0.0, 200.0),
                "emitter_z": pick(0.0, 0.0, 2000.0, -500.0),
                "follow_direction": chooser.random() < 0.3,
                "random_place": chooser.random() < 0.2,
            }
            if number >= 600:
                # 描く側は桁外れの数を既定へ戻す 見積もりが生の値で数えると、終わりの放たない
                # 時間の 1e100 で 0 粒と出て、既定の 0 秒で描いて切った粒の記録が漏れる
                wild = (1e9, 1e10, 1e30, 1.1e30, 1e100, 1e308, -1e10, -1e30, -1e100, math.inf)
                numbers = [name for name in values if not isinstance(values[name], bool)]
                for name in chooser.sample(numbers, chooser.randint(1, 3)):
                    level = chooser.choice(wild)
                    keys = (Keyframe(0, level), Keyframe(599, chooser.choice((*wild, 1.0))))
                    values[name] = AnimatedValue(level, keys if chooser.random() < 0.3 else ())
            effect = registry.require(PARTICLE_OUTPUT).create(**values)
            most = _most_particles(effect.params, 600, 60.0, math.hypot(40.0, 40.0) + 8.0)
            endless = _most_particles(effect.params, 600, 60.0, None)
            shortened += most < endless
            for frame in (chooser.randrange(600), 599):
                # 読み込みが見ている一番大きい画面（一辺 8192）で数える
                moment = QuadMoment(frame, 60.0, 600, 1.0, math.hypot(20.0, 20.0), 4096.0, 4096.0)
                drawn = len(particle_output.particle_table(effect.params, moment))
                assert drawn <= most, (number, frame, values)
                cut += drawn > 4096
        # 上限を越える組と、画面の外へ出ると言えた組が無ければ、この試験は何も見ていない
        assert cut > 50
        assert shortened > 30

    @pytest.mark.parametrize(
        ("name", "value", "rest"),
        [
            # 既定は順に 0 秒・消えない・20 個・動かない・等倍 どれも、生の値なら少なく見える
            ("出力終了調整", 1e100, "出力頻度=2000.0\n出力速度=0.0"),
            ("生存時間", 1e100, "出力頻度=2000.0\n出力速度=0.0"),
            ("出力速度", 1e100, "出力頻度=2000.0\n重力=-2000.0"),
            ("加速度", 1e100, "出力頻度=2000.0\n出力速度=100.0"),
            ("重力", 1e100, "出力頻度=2000.0\n出力速度=0.0"),
            ("拡大率", -1e100, "出力頻度=2000.0\n出力速度=0.0"),
            ("拡大速度", -1e100, "出力頻度=2000.0\n出力速度=0.0"),
        ],
    )
    def test_a_number_drawn_as_the_default_is_counted_so(
        self, name: str, value: float, rest: str
    ) -> None:
        """描く側が既定へ戻す数を生のまま数えると、切られた粒があるのに記録が出ない"""
        body = f"パーティクル出力\n{name}={value:.0f}\n{rest}"
        _, report = _map("図形\nサイズ=40", body, frames="0,599")
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_a_rate_drawn_as_the_default_is_not_counted(self) -> None:
        """1e30 を越える頻度は既定の 20 個で描く 生の値で数えると、消えていない粒が記録に出る"""
        body = f"パーティクル出力\n出力頻度={1e100:.0f}\n出力速度=0.0"
        _, report = _map("図形\nサイズ=40", body, frames="0,599")
        assert not any("同時に居る粒の数" in line for line in report.missing)

    def test_a_background_is_not_measured_by_its_size(self) -> None:
        """背景は サイズ を見ずに画面を塗る 寸法で見ると、まだ画面に居る粒を出て行った物と数える"""
        body = "パーティクル出力\n出力頻度=1000.0\n出力速度=2000.0\n拡散角度=0\n出力方向=90"
        for shape, noted in (("背景", True), ("四角形", False)):
            _, report = _map(f"図形\n図形の種類={shape}\nサイズ=100", body, frames="0,599")
            assert any("同時に居る粒の数" in line for line in report.missing) is noted, shape

    def test_no_shape_is_drawn_beyond_its_reach(self) -> None:
        """どれかの種類が枠の外へ描くと、その粒だけ上限で切れた記録が漏れる"""
        kinds = next(spec for spec in SHAPE.parameters if spec.name == "shape")
        assert isinstance(kinds, SelectSpec)
        measured = set()
        for kind, _ in kinds.choices:
            for changes in (
                {},
                {"line_width": 40.0, "outline_only": True},
                {"line_width": 40.0, "line_align": "center"},
                {"pos_x": 200.0},
                {"rotation": 33.0},
                {"bar_length": 900.0, "bar_thickness": 900.0},
                {"formula_m": 7.0, "formula_n": 0.3},
            ):
                source = SHAPE.create(shape=kind, width=120.0, height=80.0, **changes)
                reach = _shape_reach(source)
                if reach is None:
                    continue
                measured.add(kind)
                image = QImage(1200, 1200, QImage.Format.Format_ARGB32_Premultiplied)
                image.fill(0)
                painter = QPainter(image)
                values: dict[str, object] = {
                    name: value.at(0) if isinstance(value, AnimatedValue) else value
                    for name, value in source.params.items()
                }
                _draw_shape(painter, values, 1200, 1200)
                painter.end()
                alpha = np.frombuffer(image.constBits(), np.uint8).reshape(1200, 1200, 4)[..., 3]
                ys, xs = np.nonzero(alpha)
                assert len(xs)
                assert np.hypot(xs - 599.5, ys - 599.5).max() <= reach, (kind, changes)
        # 寸法で形の決まらない種類を測ると、画面いっぱいの絵を小さく見積もる
        assert not measured & {"background", "polyline", "motion_trail", "starfield"}
        assert {"rect", "ellipse", "triangle", "star"} <= measured

    @pytest.mark.parametrize("push", ["0.0", "0.000000000000000001", "0.001"])
    def test_a_tiny_acceleration_is_not_an_instant_exit(self, push: str) -> None:
        """加速度を足しただけで記録が消えると、欠けた粒に気付けない"""
        body = f"パーティクル出力\n出力頻度=1000.0\n出力速度=100.0\n拡散角度=0\n加速度={push}"
        _, report = _map("図形\nサイズ=40", body, frames="0,599")
        assert any("同時に居る粒の数" in line for line in report.missing)

    @pytest.mark.parametrize(
        ("body", "frames"),
        [
            ("出力頻度=1000.0\n出力速度=100.0", "0,59"),
            ("出力頻度=1000.0\n出力速度=2000.0", "0,599"),
            ("出力頻度=1000.0\n出力速度=0.0\n生存時間=1.0,2.0,直線移動,0", "0,599"),
            ("出力頻度=100.0\n出力速度=400.0\n重力=400.00", "0,35999"),
            ("出力頻度=1000.0\n出力速度=0.0\n出力終了調整=57.0", "0,3599"),
        ],
    )
    def test_particles_that_fit_are_not_counted(self, body: str, frames: str) -> None:
        # 数え過ぎると、同じ絵が出ているのに消えたと書かれ、本当に消えた物が埋もれる
        _, report = _map("図形\nサイズ=40", f"パーティクル出力\n{body}", frames=frames)
        assert not report.missing

    def test_aviutl1_particles_stay_the_previous_effect(self) -> None:
        """AviUtl1 の物は測っていない 新しい種類へ替えると、今まで読めた .exo の粒の動きが変わる

        向きの換算を間違えると、粒が真下ではなく右へ飛ぶ 生存時間 0 を 0 秒にすると粒が出ない
        """
        clip, report = _map(
            "図形\nサイズ=40",
            "パーティクル出力\n出力頻度=20.0\n出力速度=400.0\n加速度=400.0\n出力方向=90.00\n"
            "生存時間=0.0",
            generation=1,
        )
        assert clip is not None
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        # 出力方向 90 は左 粒の放つ角度は 90 が真下なので 180
        assert _value(particles.params, "emit_angle") == 180.0
        assert _value(particles.params, "lifetime") > 2203.0 / 400.0
        assert "パーティクル出力の項目: 加速度" in report.missing

    def test_group_control_and_image_composite(self) -> None:
        """グループ制御を読めないと、受け持つレイヤーが動かない"""
        clip, report = _map(
            "グループ制御\nX=100.00\nY=0.00\nZ=0.00\nGroup=1\nX軸回転=0.00\nY軸回転=0.00\n"
            "Z軸回転=0.00\n拡大率=100.000\n対象レイヤー数=2"
        )
        assert clip is not None and clip.source is not None
        assert clip.source.kind == GROUP.kind
        assert not report.missing
        clip, report = _map("画像合成(オブジェクト)\n対象レイヤー数=1", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.params.get("as_one") is True
        assert not report.missing

    def test_a_sound_group_left_at_its_defaults_changes_nothing(self) -> None:
        """既定のまま数えると写せない所が残る 動かした物を読み飛ばすと音量の違いに気付けない"""
        clip, report = _map("グループ制御(音声)\n音量=100.00\n左右=0.00\n対象レイヤー数=0")
        # 何も描かない（中身も素材も持たない）
        assert clip is None or (clip.source is None and clip.media_id is None)
        assert not report.missing

    def test_a_still_time_control_is_dropped_and_a_moved_one_is_counted(self) -> None:
        """位置を動かした時間制御を黙って捨てると、時刻のずれた作品に気付けない"""
        clip, report = _map(
            "時間制御(オブジェクト)\n位置=0.000\n繰り返し=1\nコマ落ち=1\n対象レイヤー数=0"
        )
        assert clip is None or clip.source is None
        assert not report.missing
        _, report = _map(
            "時間制御(オブジェクト)\n位置=1.000\n繰り返し=1\nコマ落ち=1\n対象レイヤー数=0"
        )
        assert report.missing

    def test_basic_output_places_like_standard_drawing(self) -> None:
        """基本出力を読めないと、置いた位置と拡大率が消える"""
        clip, report = _map(
            "図形\nサイズ=40",
            "基本出力\nX=200\nY=0\nGroup=1\n拡大率=50.000\n透明度=0.00\n合成モード=通常",
        )
        assert clip is not None
        assert not report.missing

    def test_a_moving_target_layer_count_keeps_its_first_value(self) -> None:
        """動く値を整数として読むと既定の 1 へ落ち、記録した「最初の値」と違って 2 本目が外れる"""
        clip, report = _map("グループ制御\nX=0.00\nY=0.00\n対象レイヤー数=2,3,直線移動,0")
        assert clip is not None and clip.source is not None
        assert clip.source.params[GROUP_LAYERS] == 2
        assert "グループ制御の対象レイヤー数が動く（最初の値で止める）" in report.missing


PARTICLES = (
    "パーティクル出力\nX=0.00\nY=0.00\nZ=0.00\n出力頻度={rate}\n出力速度={speed}\n"
    "出力方向=0.00\n拡散角度=0.00\n拡大率=100.000\n回転角=0.00\n重力={gravity}\n"
    "生存時間={life}"
)


def _particles(frames: str = "0,59", **values: str) -> tuple[Clip, CompatibilityReport]:
    fields = {"rate": "20.0", "speed": "400.0", "gravity": "0.00", "life": "0.0", **values}
    clip, report = _map("図形\nサイズ=40", PARTICLES.format(**fields), frames=frames, generation=1)
    assert clip is not None
    return clip, report


class TestParticleLimits:
    """AviUtl1 の パーティクル出力（``particles`` へ読む道）で、描けない分を記録する"""

    def test_too_many_particles_at_once_are_counted(self) -> None:
        """描く側は同時に 4096 粒までしか描かない 黙って通すと古い粒が消えたのに気付けない"""
        _, report = _particles(rate="1000.0", life="10.0")
        assert any("同時に居る粒の数" in line for line in report.missing)
        _, report = _particles(rate="100.0", life="10.0")
        assert not report.missing

    def test_a_moving_rate_is_counted_at_its_peak(self) -> None:
        """最初の値だけを見ると、途中で増える頻度の上限越えを見落とす"""
        _, report = _particles(rate="10.0,1000.0,直線移動,0", life="10.0")
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_a_curved_rate_is_counted_on_its_curve(self) -> None:
        """補間移動 の頻度は曲線の上で数える AviUtl2 の 1 行の補間移動はキーの値の間を出ない（#661）
        400,399,0 は 400 を超えないので、400 x 10 秒は上限の 4096 に届かず記録も出ない
        前の近似は 440 ほどまで行き過ぎ、出ない記録を出していた"""
        _, report = _particles(frames="0,1200,2400", rate="400,399,0,補間移動,0", life="10.0")
        assert not any("同時に居る粒の数" in line for line in report.missing)
        _, report = _particles(frames="0,1200,2400", rate="420,419,0,補間移動,0", life="10.0")
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_a_very_long_object_is_counted_without_walking_every_frame(self) -> None:
        """フレームを 1 つずつ見ると、尺の長い物の読み込みが返らない"""
        started = time.perf_counter()
        _, report = _particles(frames="0,999999999", rate="10.0,1000.0,直線移動,0", life="10.0")
        assert time.perf_counter() - started < 5.0
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_slow_particles_cut_short_by_the_life_limit_are_counted(self) -> None:
        """生存時間 0 の遅い粒は 30 秒で消える AviUtl2 では画面の外へ出るまで残る"""
        _, report = _particles(speed="10.0")
        assert any("生存時間 0" in line for line in report.missing)
        _, report = _particles(speed="400.0")
        assert not report.missing

    def test_a_life_longer_than_the_limit_is_counted(self) -> None:
        """寿命は 120 秒までしか持てない 200 秒を黙って切ると、古い粒が早く消えたのに気付けない
        範囲の中の寿命は記録しない"""
        clip, report = _particles(rate="1.0", speed="1.0", life="200.0")
        assert any("パーティクル出力の生存時間（120 秒より" in line for line in report.missing)
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        assert _value(particles.params, "lifetime") == 120.0
        _, report = _particles(rate="1.0", speed="400.0", life="100.0")
        assert not report.missing

    def test_held_values_outside_the_range_are_counted(self) -> None:
        """止めた出力速度・重力・生存時間が項目の範囲の外なら、収めたことを記録する

        作る所が黙って範囲へ収めるので、記録しないと AviUtl2 と違う速さで描いたのに気付けない
        """
        clip, report = _particles(rate="1.0", speed="20000.0", life="1.0")
        assert any("パーティクル出力の出力速度（20000 は" in line for line in report.missing)
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        assert _value(particles.params, "speed") < 20000.0
        _, report = _particles(rate="1.0", speed="400.0", gravity="200000.0", life="1.0")
        assert any("パーティクル出力の重力（200000 は" in line for line in report.missing)
        _, report = _particles(rate="1.0", speed="400.0", life="0.001")
        assert any("パーティクル出力の生存時間（0.001 は" in line for line in report.missing)
        _, report = _particles(rate="1.0", speed="400.0", life="1.0")
        assert not report.missing

    def test_moving_speed_and_gravity_are_held_at_their_first_value(self) -> None:
        """記録は「最初の値で止める」なのに動きを残すと、記録と違う絵になる"""
        clip, report = _particles(speed="400.0,800.0,直線移動,0", gravity="0.0,50.0,直線移動,0")
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        for name, first in (("speed", 400.0), ("gravity", 0.0)):
            value = particles.params[name]
            assert isinstance(value, AnimatedValue)
            assert not value.is_animated
            assert value.static == first
        assert "パーティクル出力の出力速度が動く（最初の値で止める）" in report.missing


def _partial(shape: str) -> Mapping[str, ParamValue]:
    clip, _ = _map(
        f"部分フィルタ\nX=0.00\nY=0.00\n回転=0.00\nサイズ=400.0\n縦横比=50.0\nぼかし=50.0\n"
        f"マスクの種類={shape}\nマスクの反転=0",
        "単色化\n強さ=100.0",
    )
    assert clip is not None
    (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
    return region.params


class TestPartialFilter:
    def test_a_squeezed_rectangle_keeps_the_vertical_softness(self) -> None:
        """AviUtl2 は縦横比で縮めた向きのぼけだけを縮める（横 ±25・縦 ±50 opf05）

        1 つの幅で両方を決めると、縦の境目が AviUtl2 の半分の幅で硬くなる
        """
        params = _partial("四角形")
        assert _value(params, "feather") == 50.0
        assert _value(params, "feather_aspect") == 200.0

    def test_a_nearly_flat_rectangle_keeps_the_vertical_softness(self) -> None:
        """縦横比 95 は縦が横の 20 倍 倍率を 1000% で切ると縦のぼかしが半分になる"""
        clip, _ = _map(
            "部分フィルタ\nサイズ=400.0\n縦横比=95.0\nぼかし=50.0\nマスクの種類=四角形",
            "単色化\n強さ=100.0",
        )
        assert clip is not None
        (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
        assert _value(region.params, "feather_aspect") == pytest.approx(2000.0)

    def test_an_ellipse_keeps_one_width(self) -> None:
        """楕円は短い方の半径で割って測るので、1 つの幅で縦も横も縮みに合う"""
        params = _partial("円")
        assert _value(params, "feather") == 50.0
        assert _value(params, "feather_aspect") == 100.0

    @pytest.mark.parametrize(("blur", "manner"), [("50.0", "aviutl"), ("0.0", "native")])
    def test_only_a_soft_edge_takes_the_aviutl_manner(self, blur: str, manner: str) -> None:
        """ぼかした境目を標準で写すと AviUtl2 と違う曲線で落ちる ぼかさない物まで変えると、
        同じ絵なのに 0.2.9 で開けない版になる"""
        clip, _ = _map(
            f"部分フィルタ\nサイズ=400.0\nぼかし={blur}\nマスクの種類=円", "単色化\n強さ=100.0"
        )
        assert clip is not None
        (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
        assert region.params["manner"] == manner


class TestPresetVersion:
    def test_a_preset_with_a_squeezed_vertical_softness_needs_the_new_version(self) -> None:
        """前の版は縦の倍率の欄を捨てて縦も横と同じ幅で描くので、黙って違う絵を当てる"""
        params = _partial("四角形")
        effect = Effect(kind="partial_filter", params=dict(params))
        written = Preset(name="互換", effects=(effect,)).to_dict()
        assert written["version"] == PRESET_VERSION == 5

    @pytest.mark.parametrize("value", [100.0, AnimatedValue(static=100.0)], ids=["number", "still"])
    def test_the_plain_vertical_softness_keeps_the_old_version(self, value: ParamValue) -> None:
        """種類だけで版を上げると、前の版で同じに描ける部分フィルタまで前の版で読めなくなる"""
        effect = Effect(kind="partial_filter", params={"feather_aspect": value})
        assert Preset(name="前と同じ", effects=(effect,)).to_dict()["version"] == 1

    @pytest.mark.parametrize(
        ("feather", "version"),
        [(True, 5), (False, 1), (1, 5), (0.0, 1)],
        ids=["true", "false", "one", "zero"],
    )
    def test_the_softness_is_read_like_the_drawing(self, feather: ParamValue, version: int) -> None:
        """描く側は真偽を 1 と 0 で読む ``feather=True`` は幅 1 のぼかしで、縦の倍率が効く"""
        effect = Effect(
            kind="partial_filter",
            params={"feather": feather, "feather_aspect": AnimatedValue(static=200.0)},
        )
        assert Preset(name="真偽", effects=(effect,)).to_dict()["version"] == version

    @pytest.mark.parametrize(
        "params",
        [
            {
                "feather": AnimatedValue(keyframes=(Keyframe(0, 0.0), Keyframe(30, 0.0))),
                "feather_aspect": AnimatedValue(static=200.0),
            },
            {
                "feather": AnimatedValue(static=10.0),
                "feather_aspect": AnimatedValue(
                    keyframes=(Keyframe(0, 100.0), Keyframe(30, 100.0))
                ),
            },
        ],
        ids=["still-softness", "plain-ratio"],
    )
    def test_keys_that_never_leave_the_plain_value_keep_the_old_version(
        self, params: dict[str, ParamValue]
    ) -> None:
        """キーがあっても値が全部前の版と同じなら、絵も前の版と同じ キーがあるだけで版を
        上げると、前の版の一覧から外れる"""
        effect = Effect(kind="partial_filter", params=params)
        assert Preset(name="キーだけ", effects=(effect,)).to_dict()["version"] == 1

    def test_a_sharp_rectangle_keeps_the_old_version(self) -> None:
        """ぼかし 0 の長方形でも縦横比から倍率は入る 倍率は境目のぼかしの幅に掛かるだけなので
        絵は前の版と同じ 倍率だけで版を上げると、前の版で同じに描けるプリセットまで読めない"""
        clip, _ = _map(
            "部分フィルタ\nサイズ=400.0\n縦横比=50.0\nぼかし=0.0\nマスクの種類=四角形",
            "単色化\n強さ=100.0",
        )
        assert clip is not None
        (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
        assert _value(region.params, "feather_aspect") != 100.0
        assert Preset(name="ぼかし無し", effects=(region,)).to_dict()["version"] == 1

    @pytest.mark.parametrize(
        "feather",
        [
            AnimatedValue(static=0.5),
            AnimatedValue(keyframes=(Keyframe(0, 0.0), Keyframe(30, 10.0))),
        ],
        ids=["still", "moving"],
    )
    def test_a_soft_edge_with_the_ratio_needs_the_new_version(self, feather: ParamValue) -> None:
        """ぼかしが少しでも効く間は、縦の倍率で絵が変わる"""
        effect = Effect(
            kind="region_blur",
            params={"feather": feather, "feather_aspect": AnimatedValue(static=200.0)},
        )
        assert (
            Preset(name="ぼかし有り", effects=(effect,)).to_dict()["version"] == PRESET_VERSION == 5
        )

    @pytest.mark.parametrize("kind", ["source", "vignette", PARTICLE_OUTPUT])
    def test_scenery_needs_the_new_version(self, kind: str) -> None:
        """版 4 を読む本体は風景を描かず、周辺ボケ光量もパーティクル出力も掛けずに黙って当てる"""
        from sashimono.effects import registry
        from sashimono.effects.scenery import SNOW

        if kind == "source":
            preset = Preset(name="雪", source=SNOW.create())
        else:
            preset = Preset(name="周辺", effects=(registry.require(kind).create(),))
        assert preset.to_dict()["version"] == PRESET_VERSION == 5

    def test_a_manner_alone_needs_the_same_version(self) -> None:
        """0.2.10 の段は 1 つ 効き方だけのプリセットも風景と同じ版 5 で書く 0.2.9 は効き方の欄を
        捨てて標準の効き方で黙って当てる（版 4 は作りかけの間だけ書いた番号）"""
        effect = Effect(kind="noise", params={"manner": "aviutl"})
        assert Preset(name="効き方", effects=(effect,)).to_dict()["version"] == PRESET_VERSION


class TestProjectVersion:
    """作品は使った物で決まる一番低い版で書く

    風景と周辺ボケ光量と縦のぼかしは 12（10 を読む本体は止まらずに欠けた絵で開く）
    """

    @staticmethod
    def _written(*clips: Clip) -> dict[str, object]:
        from sashimono.core.commands import AddClip, AddTrack
        from sashimono.core.io.serialize import project_to_dict
        from sashimono.core.model import Project, Track, TrackKind

        track = Track(TrackKind.VIDEO, "V1")
        project = AddTrack(track).apply(Project.create())
        for clip in clips:
            project = AddClip(track.id, clip).apply(project)
        return project_to_dict(project)

    def test_scenery_is_written_as_12_and_read_back(self) -> None:
        """11 を読む本体は雪を描く定義を知らず、黙って欠けた絵で開く 12 なら更新を求めて止まる"""
        from sashimono.core.io.serialize import AVIUTL2_FORMAT_VERSION, project_from_dict
        from sashimono.effects.scenery import SNOW

        written = self._written(Clip(timeline_start=0, duration=60, source=SNOW.create()))
        assert written["version"] == AVIUTL2_FORMAT_VERSION == 12
        project = project_from_dict(written)
        assert project.timeline.tracks[0].clips[0].source is not None

    @pytest.mark.parametrize("kind", [VIGNETTE, PARTICLE_OUTPUT])
    def test_a_new_effect_is_written_as_12(self, kind: str) -> None:
        """11 を読む本体は周辺ボケ光量とパーティクル出力を知らず、掛けないまま黙って開く"""
        from sashimono.effects import registry
        from sashimono.effects.sources import FILTER as FILTER_SOURCE

        clip = Clip(
            timeline_start=0,
            duration=60,
            source=FILTER_SOURCE.create(),
            effects=(registry.require(kind).create(),),
        )
        assert self._written(clip)["version"] == 12

    @pytest.mark.parametrize(("feather", "version"), [(50.0, 12), (0.0, 10)])
    def test_a_squeezed_soft_edge_is_written_as_12(self, feather: float, version: int) -> None:
        """縦の倍率はぼかしが効くときだけ絵を変える ぼかし 0 の長方形は 10 のまま"""
        from sashimono.effects.sources import TEXT

        region = Effect(
            kind="partial_filter",
            params={
                "feather": AnimatedValue(feather),
                "feather_aspect": AnimatedValue(200.0),
            },
        )
        clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="字"), effects=(region,))
        assert self._written(clip)["version"] == version

    def test_a_plain_work_stays_at_10(self) -> None:
        """使わない作品まで 12 にすると、10 を読む版（0.2.9）で同じ絵になる作品まで開けなくなる"""
        from sashimono.effects.sources import TEXT

        clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="字"))
        assert self._written(clip)["version"] == 10

    def test_an_alias_of_scenery_needs_the_new_clip_version(self) -> None:
        """エイリアスのクリップも作品と同じ決まり 10 のままだと前の本体が雨の無いクリップを置く"""
        from sashimono.core.io.aliases import Alias
        from sashimono.effects.scenery import RAIN
        from sashimono.effects.sources import TEXT

        rain = Alias.of("雨", Clip(timeline_start=0, duration=60, source=RAIN.create()))
        plain = Alias.of("字", Clip(timeline_start=0, duration=60, source=TEXT.create(text="字")))
        assert rain.to_dict()["clip_version"] == 12
        assert plain.to_dict()["clip_version"] == 10
        assert Alias.from_dict(rain.to_dict()).clip.source is not None


class TestPeak:
    def test_a_long_repeating_rate_is_counted_from_its_keys(self) -> None:
        """フレームや区間ごとに at() で引くと、反復移動の 3601 キーで読み込みが重くなる"""
        started = time.perf_counter()
        _, report = _particles(frames="0,3600", rate="10.0,1000.0,反復移動,0|15", life="10.0")
        assert time.perf_counter() - started < 1.0
        assert any("同時に居る粒の数" in line for line in report.missing)
