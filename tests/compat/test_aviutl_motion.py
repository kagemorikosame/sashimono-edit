"""AviUtl のトラックバーに付く「移動方法」

書き方は AviUtl2（v2.1.6a）に実際に作らせたエイリアスから読み取った
ここに並ぶ文字列は、その実物から取った行そのもの
"""

from __future__ import annotations

import dataclasses
import itertools
import math
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from sashimono.compat.aviutl import motion as motion_module
from sashimono.compat.aviutl.exo import ExoEntry, parse_exo
from sashimono.compat.aviutl.mapping import _note_dropped, _spec_value, map_object
from sashimono.compat.aviutl.motion import (
    _INTERPOLATIONS,
    _KEPT_COUNTS,
    _SCRIPTED,
    _SPENT_COUNTS,
    BakeTally,
    Motion,
    _HokanTrack,
    _Trial,
    animated_value,
    bake_budget,
    baked_object,
    claimed_points,
    has_room,
    parse_motion,
    retimed_line,
    take_keyframes,
    turned_by_partner,
)
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.mapped import MappedObject
from sashimono.core.model import AnimatedValue, Interpolation
from sashimono.core.timebase import FrameRate
from sashimono.effects.spec import CheckSpec, SelectSpec, TrackSpec

RATE = FrameRate(60)


def _object(draw: str, *, frame: str = "0,59", content: str = "テキスト=あ") -> str:
    """1 オブジェクトぶんの本文 ``draw`` は標準描画に入れる行"""
    return f"""[Object]
frame={frame}
[Object.0]
effect.name=テキスト
サイズ=64.00
{content}
[Object.1]
effect.name=標準描画
{draw}
合成モード=通常
"""


def _mapped(draw: str, *, frame: str = "0,59") -> tuple[MappedObject, CompatibilityReport]:
    report = CompatibilityReport()
    document = parse_exo(_object(draw, frame=frame))
    item = map_object(document.objects[0], RATE, report=report)
    assert item is not None
    return item, report


def _transform(draw: str, *, frame: str = "0,59") -> tuple[dict[str, object], CompatibilityReport]:
    item, report = _mapped(draw, frame=frame)
    effects = item.clip.effects
    assert effects, "変形エフェクトが作られていない"
    return dict(effects[0].params), report


def _animated(value: object) -> AnimatedValue:
    assert isinstance(value, AnimatedValue)
    return value


def _plain(value: float) -> str:
    """AviUtl の値の書き方（指数を使わない十進）"""
    return format(value, "f")


class TestParsing:
    def test_a_plain_number_has_no_method(self) -> None:
        # 動きの無いただの数を読めないと、縦横比=0.000 のような行まで既定値へ置き換わり、
        # 互換性レポートが読めない値の行で埋まる
        assert parse_motion("0.000") == Motion(values=(0.0,))

    def test_values_method_and_flags(self) -> None:
        # 値と移動方法と旗の切れ目を取り違えると、AviUtl で動いていた項目が読み込み後に
        # 止まるか、別の移動方法として記録される
        motion = parse_motion("-0.01,149.16,300.00,直線移動,0")
        assert motion == Motion(values=(-0.01, 149.16, 300.0), method="直線移動", flags=0)

    def test_the_script_setting_comes_after_the_bar(self) -> None:
        # 反復移動 と 回転 は .tra2 のスクリプト 設定値が旗の後ろに付く
        assert parse_motion("0,0,回転,4|360") == Motion(
            values=(0.0, 0.0), method="回転", flags=4, extra="360"
        )

    def test_an_expression_keeps_its_commas(self) -> None:
        # 参照式にはカンマが入りうる 先に割ると式が途中で切れる
        motion = parse_motion("100.000,200.000,瞬間移動,8|max(0,time)")
        assert motion is not None
        assert motion.extra == "max(0,time)"
        assert motion.flags == 8

    def test_text_is_not_a_number(self) -> None:
        # None で例外を出すと項目の無いオブジェクトで .exo の読み込みが止まり、
        # 文字を数として返すと既定値へ戻したことが互換性レポートに残らない
        assert parse_motion("Rounded Mplus 1c Black") is None
        assert parse_motion(None) is None


class TestKeyframes:
    def test_a_middle_point_becomes_a_keyframe(self) -> None:
        # 中間点を置けないと、途中で 150 を通る AviUtl の動きが 0 から 300 への直線になる
        params, _ = _transform("X=0,150,300,直線移動,0", frame="244,333,423")
        pos_x = _animated(params["pos_x"])
        placed = [(k.frame, k.value) for k in pos_x.keyframes]
        assert placed == [(0, 0.0), (89, 150.0), (179, 300.0)]
        assert pos_x.at(89) == 150.0

    def test_two_values_span_the_whole_clip(self) -> None:
        # 中間点より値が少ないファイル 動きは両端へ寄せて残し、落ちた分は記録する
        # ここが壊れると、普通の時間制御まで「値数不足」として記録され、
        # 多い順の並びが実際の穴と食い違う
        params, report = _transform("X=0,300,直線移動(時間制御),0", frame="244,333,423")
        pos_x = _animated(params["pos_x"])
        assert [k.frame for k in pos_x.keyframes] == [0, 179]
        # 時間制御は中間点を見ない決まりなので、値 2 つは壊れた形ではない
        assert not any("中間点より値が少ない" in line for line in report.lines())

    def test_an_instant_move_holds_its_value(self) -> None:
        # 瞬間移動で切り替わる拡大率が、読み込み後は区間をかけてじわじわ大きくなる
        params, _ = _transform("拡大率=100,200,瞬間移動,0")
        scale = _animated(params["scale"])
        assert scale.keyframes[0].interpolation is Interpolation.HOLD
        assert scale.at(30) == 100.0
        assert scale.at(59) == 200.0

    def test_the_y_axis_is_flipped(self) -> None:
        # AviUtl の Y は下が正 こちらは上が正
        params, _ = _transform("Y=0,100,直線移動,0")
        assert _animated(params["pos_y"]).at(59) == -100.0

    def test_a_still_value_stays_still(self) -> None:
        # 同じ値が並ぶだけならキーフレームは要らない
        params, _ = _transform("X=50,50,50,直線移動,0", frame="0,30,59")
        assert _animated(params["pos_x"]) == AnimatedValue(50.0)


class TestInterpolatedMove:
    """補間移動の曲線 AviUtl2 v2.1.6a に描かせた 1 フレームずつの位置と比べる（#605 の m6hk m7hk）

    数は ``tools/aviutl_motion_probes.py`` で 600 動かした四角の真ん中を測った物
    """

    @pytest.mark.parametrize(
        ("flags", "measured"),
        [
            # フレーム 10 20 30 40 50 での X
            (0, (-203.0, -99.0, 5.0, 110.0, 213.0)),
            (1, (-261.0, -170.0, -54.0, 75.0, 202.0)),
            (2, (-190.0, -62.0, 66.0, 181.0, 268.0)),
            (3, (-248.0, -133.0, 7.0, 146.0, 257.0)),
        ],
    )
    def test_two_values_follow_the_measured_curve(
        self, flags: int, measured: tuple[float, ...]
    ) -> None:
        # 旗 0 でも直線ではなく、両端が少し遅い 旗を取り違えると緩急が逆になる
        params, report = _transform(f"X=-300,300,補間移動,{flags}")
        moving = _animated(params["pos_x"])
        for frame, expected in zip((10, 20, 30, 40, 50), measured, strict=True):
            assert float(moving.at(frame)) == pytest.approx(expected, abs=3.0)
        assert not any("補間移動" in line for line in report.lines())

    def test_the_curve_is_a_bezier_the_editor_can_change(self) -> None:
        # 焼いた値にすると、読み込んだ後に Sashimono の画面から曲線を直せない
        params, _ = _transform("X=-300,300,補間移動,0")
        first = _animated(params["pos_x"]).keyframes[0]
        assert first.interpolation is Interpolation.BEZIER

    @pytest.mark.parametrize(
        ("line", "frame", "measured"),
        [
            # フレーム 5 10 15 25 40 50 での X（#605 の m6hk02 と #661 の m9hk の測った値）
            (
                "-300,300,-300,補間移動,0",
                "0,20,59",
                (-99.0, 108.0, 252.0, 267.0, 32.0, -139.0),
            ),
            (
                "-300,-200,300,補間移動,0",
                "0,30,59",
                (-296.0, -286.0, -271.0, -229.0, -64.0, 134.0),
            ),
        ],
    )
    def test_mid_points_follow_the_measured_curve(
        self, line: str, frame: str, measured: tuple[float, ...]
    ) -> None:
        # 前は測った形に寄せた近似で、折り返しのそばで 20 画素ほどずれた（#661）
        # AviUtl2 と同じ式で写すので 1 画素の内に重なり、近似の記録も出ない
        params, report = _transform(f"X={line}", frame=frame)
        moving = _animated(params["pos_x"])
        for at, expected in zip((5, 10, 15, 25, 40, 50), measured, strict=True):
            assert float(moving.at(at)) == pytest.approx(expected, abs=1.0)
        middle = int(frame.split(",")[1])
        assert float(moving.at(middle)) == pytest.approx(float(line.split(",")[1]))
        assert not any("補間移動" in text for text in report.lines())

    def test_mid_points_stay_editable_beziers(self) -> None:
        # 焼いた値（1 フレームずつの点）にすると、読み込んだ後に画面から曲線を直せない
        params, _ = _transform("X=-300,300,-300,補間移動,0", frame="0,20,59")
        moving = _animated(params["pos_x"])
        assert len(moving.keyframes) < 40
        assert moving.keyframes[0].interpolation is Interpolation.BEZIER
        assert moving.keyframes[-1].frame == 59

    @staticmethod
    def _between(line: str, frames: tuple[int, ...]) -> tuple[list[float], CompatibilityReport]:
        """フレームの間の時刻での、写した値と式の差"""
        report = CompatibilityReport()
        value = animated_value(line, points=frames, log=report, label="X")
        motion = parse_motion(line)
        assert motion is not None
        track = _HokanTrack.build(motion.values, frames)
        assert track is not None
        gaps = [
            abs(float(value.at(frame + part)) - track.at(frame + part)[0])
            for frame in range(frames[-1])
            for part in (0.125, 0.25, 0.5, 0.75, 0.875)
        ]
        return gaps, report

    def test_between_frames_follow_the_curve(self) -> None:
        # モーションブラーはフレームの間の時刻でも位置を読む 区切りは式とフレームの間も比べて決める
        gaps, report = self._between("-300,300,-300,補間移動,0", (0, 20, 59))
        assert max(gaps) <= 0.05
        assert not any("1 フレームの区間" in line for line in report.lines())

    def test_the_whole_piece_is_within_the_limit(self) -> None:
        # 区切りの中の 7 つの時刻だけで比べると、その間で上限を越えても気付かない
        # （PR #669 の CodeRabbit の指摘 74 から 77 の区切りが 75.65 フレームの辺りで 0.051 ずれた）
        line, frames = "314,-341,-169,補間移動,0", (0, 67, 77)
        report = CompatibilityReport()
        value = animated_value(line, points=frames, log=report, label="X")
        track = _HokanTrack.build((314.0, -341.0, -169.0), frames)
        assert track is not None
        worst = max(
            abs(float(value.at(step / 200.0)) - track.at(step / 200.0)[0])
            for step in range(77 * 200 + 1)
        )
        assert worst <= 0.05
        assert not any("1 フレームの区間" in text for text in report.lines())

    @pytest.mark.parametrize(
        ("line", "frames"),
        [("0,600,0,補間移動,0", (0, 1, 2)), ("0,100,300,0,補間移動,0", (0, 1, 2, 3))],
    )
    def test_a_one_frame_step_keeps_its_curve(self, line: str, frames: tuple[int, ...]) -> None:
        # 1 フレームの区間を直線にすると、0,600,0 の 0.5 フレームが式の 375 ではなく 300 になる
        # （PR #669 の Codex の指摘） キーは整数のフレームにしか打てず 9 次の式を 1 本のベジェで
        # 表しきれないので、いちばん近い形にして（600 動いて 0.6 の内）記録に残す
        gaps, report = self._between(line, frames)
        assert max(gaps) <= 1.0
        assert any("1 フレームの区間" in line for line in report.lines())

    def test_a_pair_turns_a_corner_together(self) -> None:
        # AviUtl2 は X と Y が両方 補間移動 で旗も同じなら、両方の値で中間点の速さを決める
        # 1 行ずつ決めると、直角の角で止まってしまい 15 画素ずれる（#661 の m9hk38）
        params, _ = _transform("X=-300,0,0,補間移動,3\nY=0,0,200,補間移動,3", frame="0,30,59")
        across = _animated(params["pos_x"])
        down = _animated(params["pos_y"])
        # Sashimono の Y は上が正 AviUtl2 の Y=200 は -200 になり、角の手前で少し上へ膨らむ
        for at, x, y in (
            (10, -226.0, 8.0),
            (25, -37.0, 12.0),
            (40, 14.0, -72.0),
            (50, 7.0, -158.0),
        ):
            assert float(across.at(at)) == pytest.approx(x, abs=1.0)
            assert float(down.at(at)) == pytest.approx(y, abs=1.0)

    def test_a_pair_with_other_flags_moves_alone(self) -> None:
        # 旗の違う相手は混ぜない AviUtl2 も 1 行ずつ決め、角で止まった（#661 の m9hk54）
        params, _ = _transform("X=-300,0,0,補間移動,3\nY=0,0,200,補間移動,0", frame="0,30,59")
        across = _animated(params["pos_x"])
        for at, x in ((10, -219.0), (25, -26.0), (40, 0.0), (50, 0.0)):
            assert float(across.at(at)) == pytest.approx(x, abs=1.0)

    def test_a_pair_of_turning_rows_shares_its_pace(self) -> None:
        # 部分フィルタの X と Y を 補間移動(回転) にした道筋（opf21 opf22 で AviUtl2 に描かせた
        # 四角の真ん中を読んだ） 相手を見ずに読むと、X で 22・Y で 32 画素ずれた所を通る
        x, y = "-500,500,0", "0,300,-300"
        turning = "補間移動(回転),0"
        both = [f"{x},{turning}", f"{y},{turning}"]
        mixed = [f"{x},補間移動,0", f"{y},{turning}"]
        at = (6, 12, 18, 24, 30)
        measured = (
            (both, (-116.0, 266.0, 478.0, 498.0, 441.0), (146.0, 274.0, 311.0, 254.5, 162.0)),
            # 移動方法の違う行は、相手を見ずに 1 行ずつ決まる
            (mixed, (-106.0, 287.0, 487.0, 483.0, 419.0), (129.0, 242.0, 297.0, 277.0, 193.0)),
        )
        for group, xs, ys in measured:
            for axis, seen in enumerate((xs, ys)):
                value = animated_value(
                    group[axis],
                    points=(0, 20, 59),
                    log=CompatibilityReport(),
                    label="部分フィルタ",
                    group=group,
                    axis=axis,
                )
                assert [value.at(frame) for frame in at] == pytest.approx(seen, abs=0.6)

    def test_a_flat_segment_stays_flat(self) -> None:
        # AviUtl2 は値の同じ区間で 1 画素も動かなかった 曲線にすると行き過ぎて戻る
        params, _ = _transform("X=-300,-300,300,補間移動,0", frame="0,20,59")
        moving = _animated(params["pos_x"])
        stop = moving.keyframes[1].frame
        assert all(float(moving.at(frame)) == -300.0 for frame in range(stop + 1))


class TestWhatCannotBeCopied:
    def test_an_expression_is_recorded_and_frozen(self) -> None:
        # 参照式を値の並びのまま動かすと、AviUtl と違う動きが出たまま
        # 互換性レポートにも残らない
        params, report = _transform("拡大率=150,200,瞬間移動,8|100+time*10")
        assert _animated(params["scale"]) == AnimatedValue(150.0)
        assert any("参照式" in line for line in report.lines())

    def test_time_control_with_a_curve_is_recorded(self) -> None:
        # 曲線の書かれた時間制御は伸縮を写せない 互換性レポートに出ないと速さの違いに気付けない
        params, report = _transform("X=0,300,直線移動(時間制御),0|1")
        assert _animated(params["pos_x"]).is_animated
        assert any("時間制御" in line for line in report.lines())

    def test_time_control_without_a_curve_is_a_straight_move(self) -> None:
        # 曲線の無い時間制御は AviUtl2 で直線移動と 0.5 画素も違わなかった（#460 の 5 回目）
        # 数えると、写せている物が穴の一覧に並ぶ
        params, report = _transform("X=0,300,直線移動(時間制御),0")
        assert _animated(params["pos_x"]).is_animated
        assert not any("時間制御" in line for line in report.lines())

    def test_an_unknown_method_is_recorded(self) -> None:
        # 知らない移動方法を直線で動かすと AviUtl と違う動きが出て、
        # 互換性レポートにも名前が残らず、次に埋める穴が分からない
        params, report = _transform("X=10,300,未知の移動,0")
        assert _animated(params["pos_x"]) == AnimatedValue(10.0)
        assert any("未知の移動" in line for line in report.lines())


class TestSpinAndTurn:
    """回転 と (回転) の付く移動方法

    AviUtl2 v2.1.6a に描かせて測った（#606 の m6rt m6lr m7rt m7lr）
    """

    def test_spin_turns_the_start_around_the_end(self) -> None:
        # X だけ 回転 なら e + (s - e)(cos - sin) 止めると画面の外まで回る動きが消える
        params, report = _transform("X=0,100,回転,0|360")
        moving = _animated(params["pos_x"])
        # 測った値 フレーム 15 で 203、59 で 0 へ戻る
        assert float(moving.at(0)) == pytest.approx(0.0)
        assert float(moving.at(15)) == pytest.approx(203.0, abs=1.5)
        assert float(moving.at(59)) == pytest.approx(0.0, abs=1e-6)
        assert not any("回転" in line for line in report.lines())

    def test_spin_on_both_axes_draws_a_circle(self) -> None:
        # X と Y が両方 回転 なら、始めの点を終わりの点の周りに回す（m7rt02 で 0.5 画素以内）
        params, _ = _transform("X=0,100,回転,0|360\nY=0,50,回転,0|360")
        x = _animated(params["pos_x"])
        y = _animated(params["pos_y"])
        assert float(x.at(23)) == pytest.approx(209.0, abs=1.5)
        assert float(y.at(23)) == pytest.approx(-25.0, abs=1.5)

    @pytest.mark.parametrize(
        ("line", "sign"),
        [
            # AviUtl2 に描かせた符号（#664 の r10 カメラを 回転 で目標の所へ置き、どの面が写るかで
            # 読んだ） 負は -X の向きにずれた所 0 はちょうど始めの値
            ("X=0,100,回転,0|0", -1),
            ("X=0,-100,回転,0|0", 1),
            ("X=0,1,回転,0|0", -1),
            ("X=0,1024,回転,0|0", -1),
            ("X=0,3,回転,0|0", 0),
            ("X=0,99,回転,0|0", 0),
            ("X=0,10000,回転,0|0", 0),
            ("X=0,12.34,回転,0|0", 0),
        ],
    )
    def test_spin_keeps_the_rounding_of_aviutl2_at_the_start(self, line: str, sign: int) -> None:
        # 壊れると、回転 で目標の所へ戻るカメラの向きが AviUtl2 と食い違い、別の面を写すか何も
        # 写さない（#664 の f11 r04 の 0 コマ目） cos と sin の形ではどれもちょうど 0 になる
        params, _ = _transform(line)
        value = float(_animated(params["pos_x"]).at(0))
        assert (value > 0) - (value < 0) == sign
        assert abs(value) < 1e-9

    @pytest.mark.parametrize("axis", [0, 1, 2])
    def test_a_one_frame_spin_reads_on_every_axis(self, axis: int) -> None:
        # 壊れると、1 コマの素材の 回転 で組の Z が同じフレームのキーを 2 つ返し、.aup2 の読み込み
        # 全体が例外で止まる（PR #670 の CodeRabbit の指摘）
        group = ("0,100,回転,0|360", "0,50,回転,0|360", "200,500,回転,0|360")
        value = animated_value(
            group[axis], points=(5, 5), log=CompatibilityReport(), label="", group=group, axis=axis
        )
        # X と Y は回す前の値（端数ごと） 組の Z は 0
        expected = [0.0, -7.105427357601002e-15, 0.0][axis]
        assert float(value.at(0)) == expected

    def test_a_spin_with_points_in_reverse_is_noted(self) -> None:
        # 壊れると、逆順の中間点で組の Z が区間の確かめを通らずに点を返す
        group = ("0,100,回転,0|360", "0,50,回転,0|360", "200,500,回転,0|360")
        report = CompatibilityReport()
        value = animated_value(group[2], points=(5, 3), log=report, label="Z", group=group, axis=2)
        assert float(value.at(0)) == pytest.approx(200.0)
        assert any("設定値" in line for line in report.lines())

    def test_a_huge_spin_angle_does_not_stop_the_reading(self) -> None:
        # 壊れると、π と進みと度を掛けた途中が無限になり、三角関数の例外で読み込みが止まる
        # （PR #670 の CodeRabbit の指摘 前の math.radians は有限で返した）
        value = animated_value(
            "0,100,回転,0|1e308", points=(0, 1), log=CompatibilityReport(), label="X"
        )
        assert all(math.isfinite(float(value.at(frame))) for frame in (0, 1))

    @pytest.mark.parametrize("axis", [0, 1])
    def test_a_spin_whose_radius_squared_overflows_still_moves(self, axis: int) -> None:
        # 壊れると、差は有限でも二乗だけがあふれて半径が無限になり、動きが全部捨てられて止まる
        # （PR #670 の CodeRabbit の指摘 AviUtl1 の位置は範囲で止めないので届く）
        line = "0," + "1" + "0" * 155 + ",回転,0|90"
        group = (line, line, "0")
        value = animated_value(
            group[axis], points=(0, 1), log=CompatibilityReport(), label="", group=group, axis=axis
        )
        assert value.is_animated
        assert all(math.isfinite(float(value.at(frame))) for frame in (0, 1))
        assert float(value.at(0)) == pytest.approx(0.0, abs=1e141)

    def test_spin_values_keep_their_bits(self) -> None:
        # 壊れると、長さと始めの角を外へ出したときに端数のビットが変わり、AviUtl2 と違う向きを写す
        group = ("0,100,回転,0|360", "0,50,回転,0|360", "0")
        x = animated_value(
            group[0], points=(0, 30), log=CompatibilityReport(), label="X", group=group, axis=0
        )
        y = animated_value(
            group[1], points=(0, 30), log=CompatibilityReport(), label="Y", group=group, axis=1
        )
        assert float(x.at(0)) == 0.0
        assert float(x.at(7)) == 139.27324844164832
        assert float(y.at(7)) == -54.678612700209996

    def test_turned_positions_go_the_short_way_round(self) -> None:
        # 直線移動(回転) は X Y Z を角度の組と見て短い向きで回す X は -120 から ±180 をまたいで 120
        params, _ = _transform(
            "X=-300,300,直線移動(回転),0\nY=-150,150,直線移動(回転),0\nZ=0,0,直線移動(回転),0"
        )
        x = _animated(params["pos_x"])
        y = _animated(params["pos_y"])
        assert float(x.at(5)) == pytest.approx(-131.5, abs=1.0)
        assert float(x.at(45)) == pytest.approx(151.0, abs=1.0)
        assert float(y.at(45)) == pytest.approx(-18.0, abs=1.0)


class TestDrawingGroups:
    """描画設定の項目は組の相手と一緒に読む（#606） 組を添えないと 1 つ目の決まりで動く"""

    @staticmethod
    def _drawn(lines: str, key: str) -> AnimatedValue:
        from sashimono.compat.aviutl.mapping import _drawn

        entry = parse_exo(_object(lines)).objects[0].entries[1]
        return _drawn(entry, key, (0, 59), CompatibilityReport())

    def test_spin_leaves_the_depth_alone(self) -> None:
        # AviUtl2 は Z を 0 から 300 の 回転 にしても面積が 20000 のまま（m7rt03）
        # 組の 1 つ目として回すと、奥へ動いて縮む
        depth = self._drawn("Z=0,300,回転,0|360", "Z")
        assert all(float(depth.at(frame)) == 0.0 for frame in range(60))

    def test_spin_puts_the_depth_at_zero(self) -> None:
        # 始めの値が 0 でなくても 0 になる（Z 200 から 500 と -300 から 200 #592 の probe11）
        # 始めの値のまま残すと、奥や手前に置いたままの大きさで出る
        depth = self._drawn("Z=200,500,回転,0|360", "Z")
        assert all(float(depth.at(frame)) == 0.0 for frame in range(60))

    def test_a_turned_position_moves_the_depth_too(self) -> None:
        # X Y Z が (回転) なら Z も角度の組から戻した値で動く AviUtl2 は絵の大きさが
        # 1.21 倍（Z -180）から 0.86 倍（Z 167）まで変わった（m7lr01）
        lines = "X=-300,300,直線移動(回転),0\nY=-150,150,直線移動(回転),0\nZ=0,0,直線移動(回転),0"
        depth = self._drawn(lines, "Z")
        assert abs(float(depth.at(0))) == pytest.approx(180.0, abs=0.5)
        assert float(depth.at(29)) == pytest.approx(162.4, abs=1.0)


class TestInterpolatedTurn:
    """補間移動(回転) の中間点 AviUtl2 v2.1.6a に描かせた位置と比べる（#661 の m6lr m9lr）"""

    @staticmethod
    def _turn(
        group: tuple[str, str, str], axis: int, frames: tuple[int, ...]
    ) -> tuple[AnimatedValue, CompatibilityReport]:
        report = CompatibilityReport()
        value = animated_value(
            group[axis], points=frames, log=report, label="", group=group, axis=axis
        )
        return value, report

    def test_a_turn_does_not_stop(self) -> None:
        # 補間移動 と違い、折り返す中間点でも止まらずに向きを変える（m6lr05）
        # 前は区間ごとに値が 2 つの形で回し、8 画素ずれて近似の記録を出していた
        group = ("-300,300,-300,補間移動(回転),0", "0", "0")
        x, report = self._turn(group, 0, (0, 20, 59))
        for frame, expected in ((5, 32.0), (10, -6.0), (15, -42.0), (25, -54.0), (40, -4.0)):
            assert float(x.at(frame)) == pytest.approx(expected, abs=1.0)
        assert not any("補間移動(回転)" in line for line in report.lines())

    def test_a_wide_step_goes_the_long_way(self) -> None:
        # 0 から 170 は短い向き（+170）ではなく -190 回った 内側の点どうしが 180 度より離れ、
        # 短い向きで結ぶため（m9lr14） 短い向きで回すと 180 度ずれる
        group = ("0,170,補間移動(回転),0", "0", "0")
        x, _ = self._turn(group, 0, (0, 59))
        for frame, expected in ((10, -12.0), (30, -96.0), (50, 179.0)):
            assert float(x.at(frame)) == pytest.approx(expected, abs=1.0)

    def test_a_pair_turns_on_the_sphere(self) -> None:
        # X と Y が両方 補間移動(回転) なら、向きのまま曲げて回す 軸ごとに曲げると 4 画素ずれる
        # （m9lr13）
        group = ("-60,20,60,補間移動(回転),0", "30,-30,40,補間移動(回転),0", "0")
        x, _ = self._turn(group, 0, (0, 25, 59))
        y, _ = self._turn(group, 1, (0, 25, 59))
        for frame, across, down in ((10, -31.0, 6.0), (30, 29.0, -25.0)):
            assert float(x.at(frame)) == pytest.approx(across, abs=1.0)
            assert float(y.at(frame)) == pytest.approx(down, abs=1.0)

    def test_a_still_segment_that_bends_is_sampled(self) -> None:
        # 0,0,90 の始めの区間は両端の向きが同じでも、内側の点のせいで途中が動く
        # 両端の差だけで点の数を決めると頭と終わりしか打たず、フレーム 19 が 4.8 ずれる
        # （PR #669 の CodeRabbit の指摘）
        group = ("0,0,90,補間移動(回転),0", "0", "0")
        x, _ = self._turn(group, 0, (0, 30, 59))
        nodes = motion_module._continuous(
            [motion_module._quaternion(angle, 0.0, 0.0) for angle in (0.0, 0.0, 90.0)]
        )
        inner = motion_module._rotated_inner(nodes)
        for frame in range(31):
            amount = frame / 30.0
            turned = motion_module._slerp(nodes[0], nodes[1], amount)
            bent = motion_module._slerp(inner[0], inner[1], amount)
            exact = motion_module._angles(
                motion_module._slerp(turned, bent, 4.0 * amount * (1.0 - amount))
            )[0]
            # 点は回る量ごとに打ち、間のフレームは直線で結ぶ ほかの回転と同じく 0.1 度の内に収める
            assert float(x.at(frame)) == pytest.approx(exact, abs=0.1), frame


class TestTurnedEdges:
    """(回転) と 回転 の端の扱い（PR #647 のレビュー）"""

    def test_a_turned_value_jumps_at_the_fold(self) -> None:
        # AviUtl2 は X 170 から 190 の (回転) で 180 から -180 へ 1 フレームで飛んだ（m8lr02）
        # 間を空けて打った点を直線で結ぶと、途中のフレームだけ 0 付近へ寄る
        group = ("170,190,直線移動(回転),0", "0", "0")
        x = animated_value(
            group[0], points=(0, 7200), log=CompatibilityReport(), label="", group=group, axis=0
        )
        assert float(x.at(3599)) == pytest.approx(180.0, abs=0.1)
        assert float(x.at(3601)) == pytest.approx(-180.0, abs=0.1)
        assert all(abs(float(x.at(frame))) > 169.0 for frame in range(0, 7201, 37))

    def test_a_turned_angle_keeps_going_the_same_way(self) -> None:
        # 角度として描く項目は ±180 で戻さない 戻すと 1 周逆へ回る
        # （m8lr03 は 170 から 190 へ回った）
        group = ("0", "0", "170,190,直線移動(回転),0")
        z = animated_value(
            group[2],
            points=(0, 59),
            log=CompatibilityReport(),
            label="",
            group=group,
            axis=2,
            angular=True,
        )
        values = [float(z.at(frame)) for frame in range(60)]
        assert values[0] == pytest.approx(170.0) and values[-1] == pytest.approx(190.0)
        assert all(b >= a - 1e-6 for a, b in itertools.pairwise(values))

    def test_a_turn_without_a_group_moves_straight(self) -> None:
        # AviUtl2 は組の無い 拡大率 の (回転) を 100 から 200 へまっすぐ大きくした（m8lr01）
        params, _ = _transform("拡大率=100,200,直線移動(回転),0")
        assert float(_animated(params["scale"]).at(59)) == pytest.approx(200.0)

    def test_straight_up_keeps_its_direction(self) -> None:
        # Y が 90 度では X と Z が同じ軸になる 丸めの残りから解くと別の向きになる
        from sashimono.compat.aviutl.motion import _angles, _quaternion

        back = _angles(_quaternion(0.0, 90.0, 45.0))
        assert back == pytest.approx((0.0, 90.0, 45.0), abs=1e-6)

    def test_too_few_values_for_the_points_are_recorded(self) -> None:
        # 中間点の値を落として両端で回すのに記録しないと、違う動きに気付けない
        params, report = _transform(
            "X=0,60,直線移動(回転),0\nY=0,0,直線移動(回転),0", frame="0,20,59"
        )
        assert _animated(params["pos_x"]).is_animated
        assert any("中間点より値が少ない" in line for line in report.lines())

    def test_an_expression_partner_does_not_swing_the_spin(self) -> None:
        # 参照式の Y は先頭の値で止める その値の並びで X の振れ幅を変えると、止めた Y と食い違う
        params, _ = _transform("X=0,100,回転,0|360\nY=0,180,回転,8|式")
        alone, _ = _transform("X=0,100,回転,0|360")
        assert float(_animated(params["pos_x"]).at(15)) == pytest.approx(
            float(_animated(alone["pos_x"]).at(15))
        )

    def test_an_empty_new_name_does_not_hide_the_old_one(self) -> None:
        # 空の Z軸回転 が 回転=45 を隠すと、読めない値として 0 度になる
        params, _ = _transform("回転=45\nZ軸回転=")
        assert float(_animated(params["rotation"]).at(0)) == pytest.approx(45.0)

    def test_baking_stays_within_one_import(self) -> None:
        # 焼く点の合計に枠が無いと、読み込みは通るのに保存で作品ごと断られうる
        from sashimono.compat.aviutl.motion import bake_budget

        report = CompatibilityReport()
        with bake_budget(10):
            value = animated_value("0,100,回転,0|3600", points=(0, 600), log=report, label="X")
        assert not value.is_animated
        assert any("焼く点が多すぎる" in line for line in report.lines())

    def test_a_partner_read_for_the_angle_is_not_charged(self) -> None:
        # X の角度に使う Y の値は保存しない それを枠から取ると、枠に入るはずの Y が止まる
        from sashimono.compat.aviutl.motion import bake_budget

        group = ("0,60,直線移動(回転),0", "0,90,反復移動,0|15", "0")
        kept = animated_value(
            group[0], points=(0, 3), log=CompatibilityReport(), label="X", group=group, axis=0
        ).keyframes
        report = CompatibilityReport()
        with bake_budget(len(kept) + 4):
            x = animated_value(group[0], points=(0, 3), log=report, label="X", group=group, axis=0)
            y = animated_value(group[1], points=(0, 3), log=report, label="Y", group=group, axis=1)
        assert x.is_animated and y.is_animated
        assert not any("焼く点が多すぎる" in line for line in report.lines())

    def test_a_fold_right_after_a_middle_point_is_split(self) -> None:
        # 中間点の 180 の直後に -180 へ飛ぶ 区間の頭を除いてから調べると、180 から次の点までを
        # 直線で結び、途中のフレームが 0 付近へ寄る
        group = ("170,180,190,直線移動(回転),0", "0", "0")
        x = animated_value(
            group[0],
            points=(0, 3600, 7200),
            log=CompatibilityReport(),
            label="",
            group=group,
            axis=0,
        )
        assert all(abs(float(x.at(frame))) > 169.0 for frame in range(0, 7201, 7))

    @pytest.mark.parametrize(
        ("line", "group"),
        [
            ("0,100,回転,0|36000", ("0,100,回転,0|36000", "0", "0")),
            ("0,170,直線移動(回転),0", ("0,170,直線移動(回転),0", "0,170", "0")),
        ],
    )
    def test_a_turn_over_the_budget_is_refused_before_working_it_out(
        self, line: str, group: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 値を出してから数えると、捨てる点のために読み込みの時間とメモリを使う
        # 枠に入らない物は、区間の点を出す前に断る
        from sashimono.compat.aviutl import motion
        from sashimono.compat.aviutl.motion import bake_budget

        def no_work(*_args: object) -> list[tuple[int, float]]:
            raise AssertionError("枠に入らないのに区間の点を出した")

        monkeypatch.setattr(motion, "_segment", no_work)
        report = CompatibilityReport()
        with bake_budget(10):
            value = animated_value(
                line, points=(0, 600), log=report, label="X", group=group, axis=0
            )
        assert not value.is_animated
        assert any("焼く点が多すぎる" in entry for entry in report.lines())

    def test_a_move_that_just_fits_is_kept(self) -> None:
        # 点の数を多めに数えると、枠にちょうど入る動きまで止まる 4 フレームの 回転 は 4 点、
        # 7200 フレームを周期 30 で往復する 反復移動 は 241 点（PR #647 の CodeRabbit の指摘）
        from sashimono.compat.aviutl.motion import bake_budget

        for line, points, room in (
            ("0,100,回転,0|360", (0, 3), 4),
            ("0,100,反復移動,0|30", (0, 7200), 241),
        ):
            report = CompatibilityReport()
            with bake_budget(room):
                value = animated_value(line, points=points, log=report, label="X")
            assert len(value.keyframes) == room, line
            assert not any("焼く点が多すぎる" in entry for entry in report.lines())

    def test_a_huge_spin_setting_is_recorded_not_raised(self) -> None:
        # 設定値は有限でも区間の長さを掛けると無限になり、三角関数の例外で読み込みごと止まる
        report = CompatibilityReport()
        value = animated_value("0,100,回転,0|1e308", points=(0, 600), log=report, label="X")
        assert not value.is_animated
        assert any("大きすぎる" in entry for entry in report.lines())

    def test_a_template_preview_bakes_within_the_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚で選んで見るだけでも 回転 を焼く 取り込みと同じ枠で囲まないと点の数に上限が無い
        from sashimono.compat import catalog
        from sashimono.compat.aviutl import motion

        monkeypatch.setattr(motion, "_BAKE_BUDGET", 3)
        path = tmp_path / "spin.exo"
        path.write_text(_object("X=0,100,回転,0|360"), encoding="utf-8")
        report = CompatibilityReport()
        assert catalog.TemplateEntry(name="spin", path=path).load(report=report)
        assert any("焼く点が多すぎる" in line for line in report.lines())

    def test_a_turn_that_cannot_fit_skips_its_partners(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 枠に入らない (回転) のために相手の長い反復移動を作ると、捨てる計算で読み込みが遅くなる
        # 自分の点の数（区切りごとに 1 点）だけで越えるなら、相手を作る前に止める
        from sashimono.compat.aviutl import motion
        from sashimono.compat.aviutl.motion import bake_budget

        def no_work(*_args: object) -> object:
            raise AssertionError("枠に入らないのに相手の値を作った")

        monkeypatch.setattr(motion, "_scripted", no_work)
        group = ("0,60,直線移動(回転),0", "0", "0,30,反復移動,0|1")
        report = CompatibilityReport()
        with bake_budget(1):
            value = animated_value(
                group[0], points=(0, 3600), log=report, label="X", group=group, axis=0
            )
        assert not value.is_animated
        assert any("焼く点が多すぎる" in line for line in report.lines())

    @pytest.mark.parametrize("angular", [False, True])
    def test_a_flip_through_ninety_degrees_is_not_drawn_as_a_line(self, angular: bool) -> None:
        # Y が 90 度を越える所で X はちょうど 180 飛ぶ 180 を越える飛びだけを見ると、
        # 3467 と 3733 を直線で結び、3601 の X が -90 前後になる
        group = ("0,0,直線移動(回転),0", "80,100,直線移動(回転),0", "0")
        report = CompatibilityReport()
        value = animated_value(
            group[0],
            points=(0, 7200),
            log=report,
            label="X",
            group=group,
            axis=0,
            angular=angular,
        )
        assert value.at(3600) == pytest.approx(0.0, abs=1e-6)
        assert abs(value.at(3601)) == pytest.approx(180.0, abs=1e-6)

    def test_an_endless_partner_is_recorded_not_raised(self) -> None:
        # 移動量指定 の相手は有限の入力から無限の値を作りうる そのまま角度に使うと
        # 三角関数の例外で読み込みごと止まる
        # 行の値は指数を書けないので桁を並べる（1e307 を 59 フレーム進むと無限）
        group = ("0,60,直線移動(回転),0", "0", f"0,1{'0' * 307},移動量指定,0")
        report = CompatibilityReport()
        value = animated_value(group[0], points=(0, 59), log=report, label="X", group=group, axis=0)
        assert not value.is_animated
        assert any("大きすぎる" in line for line in report.lines())

    def test_a_script_move_over_the_budget_is_refused_before_working_it_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 反復移動も、枠に入らなければ折り返し点を作る前に断る
        import math

        from sashimono.compat.aviutl.motion import bake_budget

        def no_work(*_args: object) -> float:
            raise AssertionError("枠に入らないのに折り返し点を作った")

        monkeypatch.setattr(math, "cos", no_work)
        report = CompatibilityReport()
        with bake_budget(10):
            value = animated_value("0,100,反復移動,0|15", points=(0, 600), log=report, label="X")
        monkeypatch.undo()
        assert not value.is_animated
        assert any("焼く点が多すぎる" in entry for entry in report.lines())


def _in_budget(
    room: int | None, body: str, *, generation: int = 2
) -> tuple[MappedObject, CompatibilityReport, BakeTally]:
    """1 つのオブジェクトを、焼く枠 ``room`` の読み込みとして写す"""
    report = CompatibilityReport()
    parsed = parse_exo(body).objects[0]
    entries = tuple(replace(entry, generation=generation) for entry in parsed.entries)
    with bake_budget(room) as tally:
        item = map_object(replace(parsed, entries=entries), RATE, report=report)
    assert item is not None
    return item, report, tally


def _param(item: MappedObject, name: str) -> AnimatedValue:
    """写した項目の値 止まって既定値のままの項目は効果ごと省かれるので、動かない値として返す"""
    for effect in item.clip.effects:
        if name in effect.params:
            return _animated(effect.params[name])
    return AnimatedValue(0.0)


def _spin_filter(line: str) -> str:
    """X Y Z のすべてが ``line`` の 回転 フィルタを持つオブジェクト"""
    return _object("X=0") + f"[Object.2]\neffect.name=回転\nX={line}\nY={line}\nZ={line}\n"


class TestSpinFilterAxes:
    """回転 フィルタの X Y Z は、書かれた数によらず決まった組の角度（PR #647 のレビュー）"""

    def test_z_alone_stays_the_third_axis(self) -> None:
        # Z だけが書かれても組の 3 番目 組にしないと、Z が 1 つ目の決まりで 0 と 100 の間を回る
        body = _object("X=0") + "[Object.2]\neffect.name=回転\nZ=0,100,回転,0|360\n"
        item, _, _ = _in_budget(None, body)
        turn = _param(item, "rotation")
        assert [turn.at(frame) for frame in (0, 15, 30, 45, 59)] == [0.0] * 5

    def test_every_axis_is_an_angle(self) -> None:
        # 回転 フィルタの項目は名前に 回転 が無くても角度 170 から 190 は 180 を越えて回る
        # 角度として描かないと、180 から -180 へ折り返して途中が 0 になる
        body = _object("X=0") + (
            "[Object.2]\neffect.name=回転\nX=0\nY=0\nZ=170,190,直線移動(回転),0\n"
        )
        item, _, _ = _in_budget(None, body)
        assert abs(_param(item, "rotation").at(29.5)) == pytest.approx(180.0, abs=1.0)


class TestObjectBaking:
    """焼く点の枠は、オブジェクトを丸ごと焼いてみて実際に残る点で決める（PR #647 のレビュー）"""

    @pytest.mark.parametrize(("room", "kept"), [(119, False), (120, True)])
    def test_the_drawn_depth_is_counted_with_its_partner(self, room: int, kept: bool) -> None:
        # Z は奥行きとして描く（#592） X の角度に使う相手であり、自分の出力でもあるので、
        # 出力の点として数える 数えずに採ると、枠を越えて Z の 60 点が残る
        body = _object("X=0,100,回転,0|360\nY=0\nZ=0,60,直線移動(回転),0")
        item, _, tally = _in_budget(room, body)
        counts = [len(_param(item, name).keyframes) for name in ("pos_x", "pos_z")]
        assert counts == ([60, 60] if kept else [0, 0])
        assert tally.stopped == (0 if kept else 2)

    def test_the_frames_actually_used_are_counted(self) -> None:
        # 値が 2 つの行は区切りの両端だけを使う 区切りを全部数えると、枠に入る動きが止まる
        body = _object("X=0,0.1,直線移動(回転),0", frame="0,1,2,3")
        item, _, tally = _in_budget(3, body)
        assert len(_param(item, "pos_x").keyframes) == 3
        assert tally.stopped == 0

    @pytest.mark.parametrize(("room", "kept"), [(121, False), (122, True)])
    def test_every_axis_of_a_spin_filter_is_counted(self, room: int, kept: bool) -> None:
        # 回転 フィルタは X Y Z を全部出す 3 番目の 2 点を数えずに採ると、枠を越えて残る
        item, _, tally = _in_budget(room, _spin_filter("0,100,回転,0|360"))
        counts = [
            len(_param(item, name).keyframes) for name in ("rotation_x", "rotation_y", "rotation")
        ]
        assert counts == ([60, 60, 2] if kept else [0, 0, 0])
        assert tally.stopped == (0 if kept else 3)

    @pytest.mark.parametrize(("room", "kept"), [(119, False), (120, True)])
    def test_a_spinning_pair_is_kept_or_held_together(self, room: int, kept: bool) -> None:
        # X だけ回って Y が止まると、円にも止まった組にもならない
        item, _, _ = _in_budget(room, _object("X=0,100,回転,0|360\nY=0,100,回転,0|360"))
        moving = [_param(item, name).is_animated for name in ("pos_x", "pos_y")]
        assert moving == [kept, kept]

    def test_a_held_object_holds_its_partner_too(self) -> None:
        # (回転) の X は Y の反復移動を前提に回る Y だけが枠に入らずに止まると、X は止まった
        # Y と食い違う動きをする オブジェクトを丸ごと止める
        body = _object("X=0,60,直線移動(回転),0\nY=-300,300,反復移動,0|15")
        _, _, roomy = _in_budget(None, body)
        item, report, tally = _in_budget(roomy.baked - 1, body)
        assert not _param(item, "pos_x").is_animated
        assert not _param(item, "pos_y").is_animated
        assert tally.stopped == 2
        assert sum("焼く点が多すぎる" in line for line in report.lines()) == 2

    def test_a_partner_is_worked_out_once_per_object(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # X と Y の両方が (回転) なら同じ Z を読む 読むたびに作り直すと時間が行の数だけ増え、
        # 読み込みの終わりまで取っておくと、オブジェクトの数だけ相手の点がたまる
        # Z は奥行きとして自分でも出力する（#592）ので、1 つのオブジェクトで相手と出力の 2 回
        from sashimono.compat.aviutl import motion

        made: list[str] = []
        real = motion._scripted

        def counted(*args: object, **kwargs: object) -> object:
            made.append("z")
            return real(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(motion, "_scripted", counted)
        body = _object("X=0,60,直線移動(回転),0\nY=0,90,直線移動(回転),0\nZ=0,30,反復移動,0|15")
        report = CompatibilityReport()
        with bake_budget():
            for _ in range(2):
                map_object(parse_exo(body).objects[0], RATE, report=report)
        assert made == ["z", "z"] * 2

    def test_trials_have_their_own_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 相手の点と捨てる試しの点は出力の枠に数えないが、上限が無いと何度でも作れる
        # 焼いてみる枠が尽きたら焼かずに止める
        from sashimono.compat.aviutl import motion

        monkeypatch.setattr(motion, "_SCRATCH_BUDGET", 10)
        body = _object("X=0,60,直線移動(回転),0\nZ=0,30,反復移動,0|15")
        item, _, tally = _in_budget(None, body)
        assert not _param(item, "pos_x").is_animated
        # 奥行きとして描く Z（#592）も同じオブジェクトの焼く行なので、一緒に止まる
        assert not _param(item, "pos_z").is_animated
        assert tally.stopped == 2

    def test_a_random_partner_uses_the_same_seed_as_its_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ランダム移動 は項目名を乱数の種に使う 相手として作る名前が出力と違うと、(回転) の X が
        # 前提にした Y の動きと、出力された Y の動きが食い違う
        from sashimono.compat.aviutl import motion

        seen: list[str] = []
        real = motion._scripted

        def watched(motion_: object, points: object, log: object, label: str) -> object:
            seen.append(label)
            return real(motion_, points, log, label)  # type: ignore[arg-type]

        monkeypatch.setattr(motion, "_scripted", watched)
        _in_budget(None, _object("X=0,60,直線移動(回転),0\nY=-300,300,ランダム移動,0|15"))
        assert len(seen) == 2
        assert len(set(seen)) == 1

    def test_values_kept_only_for_their_first_value_are_not_counted(self) -> None:
        # 縦横比 は先頭の値だけを使う 捨てる点を残る点に数えると、枠に入る X まで止まる
        body = _object("X=0,0.1,直線移動(回転),0\n縦横比=0,100,回転,0|360")
        item, _, tally = _in_budget(3, body)
        assert len(_param(item, "pos_x").keyframes) == 3
        assert tally.stopped == 0
        assert tally.baked == 3

    def test_a_zoom_filter_width_is_not_counted(self) -> None:
        # 拡大率 の X も先頭の値だけを使う（横が動くと 1 本の値で表せない）
        body = _object("X=0,0.1,直線移動(回転),0") + (
            "[Object.2]\neffect.name=拡大率\n拡大率=100\nX=0,100,回転,0|360\nY=100\nZ=100\n"
        )
        item, _, tally = _in_budget(3, body)
        # 拡大率 も変形で写すので、描画設定の変形（後ろ）の X を見る
        assert len(_animated(item.clip.effects[-1].params["pos_x"]).keyframes) == 3
        assert tally.stopped == 0

    def test_a_turn_that_overflows_holds_its_first_value(self) -> None:
        # 値と差が有限でも、回して中心を足すと無限になりうる 作品の読み込みは無限を断るので、
        # そのまま置くと保存できた作品を開き直せない 透明度 は範囲を確かめずにクリップへ渡る
        start = "17" + "0" * 307
        end = "1" + "0" * 308
        item, report, _ = _in_budget(None, _object(f"透明度={start},{end},回転,0|360"))
        opacity = item.clip.opacity
        assert math.isfinite(opacity.static)
        assert all(math.isfinite(keyframe.value) for keyframe in opacity.keyframes)
        assert any("値が大きすぎる" in line for line in report.lines())

    def test_an_overflowing_axis_holds_its_first_value(self) -> None:
        # 回した X の途中が無限になる 止めずに渡すと、作品の読み込みが無限の値で断る
        start = "17" + "0" * 307
        end = "1" + "0" * 308
        report = CompatibilityReport()
        value = animated_value(f"{start},{end},回転,0|360", points=(0, 59), log=report, label="X")
        assert value == AnimatedValue(float(start))
        assert any("値が大きすぎる" in line for line in report.lines())

    def test_a_held_object_still_records_a_dropped_aspect_motion(self) -> None:
        # 止めて写し直すと縦横比の値にキーが残らない キーの有無で決めると、縦横比の動きを
        # 捨てた記録が消え、互換性レポートから写せなかった所が分からなくなる
        body = _object("X=0,0.1,直線移動(回転),0\n縦横比=0,100,回転,0|360")
        item, report, tally = _in_budget(2, body)
        assert not _param(item, "pos_x").is_animated
        assert tally.stopped == 1
        assert any("縦横比が動く" in line for line in report.lines())

    @pytest.mark.parametrize(("room", "kept"), [(240, True), (239, False)])
    def test_a_partial_filter_counts_the_points_it_leaves(self, room: int, kept: bool) -> None:
        # サイズ と ぼかし は幅・高さ・なじませ幅へ組み直す 残るのは X と合わせて 60 点が 4 つ
        # 読んだ点まで数えると入る枠でも止まり、組み直した点を数えないと枠を越えて残る
        body = (
            "[Object]\nframe=0,59\n[Object.0]\neffect.name=部分フィルタ\n"
            "X=-300,300,反復移動,0|15\nY=0\nサイズ=0,100,反復移動,0|15\n縦横比=0\n"
            "ぼかし=0,50,反復移動,0|15\nマスクの種類=円\n"
            "[Object.1]\neffect.name=単色化\n強さ=100.0\n"
        )
        item, report, tally = _in_budget(room, body)
        (region,) = (effect for effect in item.clip.effects if effect.kind == "partial_filter")
        assert len(_animated(region.params["center_x"]).keyframes) == (60 if kept else 0)
        assert tally.stopped == (0 if kept else 1)
        assert len(_animated(region.params["region_width"]).keyframes) == (60 if kept else 0)
        assert len(_animated(region.params["feather"]).keyframes) == (60 if kept else 0)
        # 止めて写し直したときも、範囲の動きを捨てた記録は残す
        held = "部分フィルタの範囲が動く（焼く点が多すぎるので最初の値で止める）"
        assert (held in report.missing) == (not kept)

    def test_a_curved_region_goes_straight_before_the_spin_stops(self) -> None:
        """範囲の補間移動を焼いた点に数えると、枠を越えた時に直線へ戻さず、回る X まで止まる"""
        body = (
            "[Object]\nframe=0,20,59\n[Object.0]\neffect.name=部分フィルタ\n"
            "サイズ=100,400,200,補間移動,0\n縦横比=0\nぼかし=0\nマスクの種類=円\n"
            "[Object.1]\neffect.name=回転\nX=0,100,回転,0|360\nY=0,100,回転,0|360\n"
        )

        def read(room: int | None) -> tuple[AnimatedValue, int, CompatibilityReport, BakeTally]:
            item, report, tally = _in_budget(room, body)
            (region,) = (e for e in item.clip.effects if e.kind == "partial_filter")
            spun = len(_param(item, "rotation_x").keyframes)
            return _animated(region.params["region_width"]), spun, report, tally

        width, spun, _, tally = read(None)
        assert spun > 2
        # 中間点の式（#661）どおりに区切った曲線がそのまま範囲へ写る
        size = animated_value(
            "100,400,200,補間移動,0", points=(0, 20, 59), log=CompatibilityReport(), label=""
        )
        assert len(size.keyframes) > 3
        assert [width.at(f) for f in range(60)] == pytest.approx([size.at(f) for f in range(60)])
        # 焼いてみる枠が減るのは、焼いた点の分だけ
        assert BakeTally(0).scratch - tally.scratch == tally.baked
        width, kept, report, tally = read(tally.baked + 8)
        assert (len(width.keyframes), kept, tally.stopped) == (3, spun, 0)
        assert any("補間移動の区切りが焼く枠に入らない" in text for text in report.lines())

    @pytest.mark.parametrize("shape", ["円", "四角形"])
    def test_a_region_side_that_stays_still_leaves_its_points(self, shape: str) -> None:
        """ぼかさない範囲のなじませ幅は動かない その点まで数えると、入る枠でも範囲の動きが止まる"""
        body = (
            "[Object]\nframe=0,59\n[Object.0]\neffect.name=部分フィルタ\n"
            f"サイズ=0,100,反復移動,0|15\n縦横比=0\nぼかし=0\nマスクの種類={shape}\n"
            "[Object.1]\neffect.name=単色化\n強さ=100.0\n"
        )
        item, _, tally = _in_budget(120, body)
        (region,) = (effect for effect in item.clip.effects if effect.kind == "partial_filter")
        assert len(_animated(region.params["region_width"]).keyframes) == 60
        assert (tally.left, tally.stopped) == (0, 0)

    def test_a_square_region_does_not_pay_for_the_round_one(self) -> None:
        # 使わない楕円の幅を先に作ると、その 60 点で枠を越えて範囲の動きが止まる
        body = (
            "[Object]\nframe=0,59\n[Object.0]\neffect.name=部分フィルタ\n"
            "サイズ=100\n縦横比=0\nぼかし=1,50,反復移動,0|15\nマスクの種類=四角形\n"
            "[Object.1]\neffect.name=単色化\n強さ=100.0\n"
        )
        item, _, tally = _in_budget(180, body)
        (region,) = (effect for effect in item.clip.effects if effect.kind == "partial_filter")
        assert len(_animated(region.params["feather"]).keyframes) == 60
        assert (tally.left, tally.stopped) == (0, 0)

    def test_a_blur_under_zero_between_its_points_does_not_shrink_the_region(self) -> None:
        # ぼかし は負の値を 0 で止める 点の値だけを止めると、0 を横切る区間の途中まで広がって見える
        body = (
            "[Object]\nframe=0,30,60\n[Object.0]\neffect.name=部分フィルタ\n"
            "サイズ=400\nぼかし=0,-100,100,補間移動,0\nマスクの種類=円\n"
            "[Object.1]\neffect.name=単色化\n強さ=100.0\n"
        )
        item, _, _ = _in_budget(10_000, body)
        (region,) = (effect for effect in item.clip.effects if effect.kind == "partial_filter")
        width = _animated(region.params["region_width"])
        assert [width.at(frame) for frame in range(31)] == [400.0] * 31
        # 30 から 60 の間で 0 を横切る 横切るまでは広がらない
        blur = _animated(
            animated_value(
                "0,-100,100,補間移動,0", points=(0, 30, 60), log=CompatibilityReport(), label=""
            )
        )
        for frame in range(61):
            assert width.at(frame) == pytest.approx(400.0 + 2.0 * max(blur.at(frame), 0.0))

    @pytest.mark.parametrize(("room", "kept"), [(3, True), (2, False)])
    def test_particle_values_held_at_their_first_value_are_not_counted(
        self, room: int, kept: bool
    ) -> None:
        # 生存時間・出力速度・重力 も先頭の値だけを使う 捨てる点を数えると、枠に入る X が止まる
        # 動かすのはパーティクル出力の X 標準描画の X を動かしても後ろの X=0 で上書きされ、
        # 残る X が無いまま数えの合計だけで通ってしまう
        body = _object("X=0") + (
            "[Object.2]\neffect.name=パーティクル出力\nX=0,0.1,直線移動(回転),0\nY=0\n"
            "出力頻度=20\n生存時間=1,5,反復移動,0|15\n出力速度=400,800,反復移動,0|15\n"
            "重力=0,50,反復移動,0|15\n"
        )
        # 先頭の値で止めるのは AviUtl1 の物だけ AviUtl2 の物は生まれた時の値を全部使う
        item, report, tally = _in_budget(room, body, generation=1)
        assert len(_param(item, "pos_x").keyframes) == (3 if kept else 0)
        assert tally.stopped == (0 if kept else 1)
        assert tally.baked == (3 if kept else 0)
        for key in ("生存時間", "出力速度", "重力"):
            assert f"パーティクル出力の{key}が動く（最初の値で止める）" in report.missing

    @pytest.mark.parametrize(
        "line",
        [
            "17" + "0" * 307 + ",1" + "0" * 308 + ",回転,0|360",
            "0,1" + "0" * 307 + ",移動量指定,0",
        ],
        ids=["spin", "script"],
    )
    def test_points_thrown_away_still_use_the_trial_room(self, line: str) -> None:
        # 有限でない点は作品へ渡さずに捨てるが、作る手間は掛かっている 焼いてみる枠から
        # 引かないと、捨てる点を何度作っても手間の上限にならない
        from sashimono.compat.aviutl import motion

        _, _, tally = _in_budget(None, _object(f"透明度={line}"))
        assert tally.scratch < motion._SCRATCH_BUDGET
        assert tally.baked == 0

    def test_a_still_third_axis_does_not_hold_the_others(self) -> None:
        # 組の 3 番目の 回転 は 2 点しか出さない 回るときの点の数で枠を見ると、枠が 2 点しか
        # 無いときに止まる必要の無い軸まで止まる
        line = "0,100,回転,0|360"
        report = CompatibilityReport()
        with bake_budget(2) as tally:
            value = animated_value(
                line, points=(0, 59), log=report, label="Z", group=("0", "0", line), axis=2
            )
        assert len(value.keyframes) == 2
        assert tally.stopped == 0

    def test_a_spin_filter_fits_its_exact_trial_room(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # X と Y で 120 点、Z で 2 点 Z を回るときの 60 点で確かめると、焼いてみる枠が
        # ちょうどのときに止まらなくてよいオブジェクトまで止まる
        from sashimono.compat.aviutl import motion

        monkeypatch.setattr(motion, "_SCRATCH_BUDGET", 122)
        item, _, tally = _in_budget(None, _spin_filter("0,100,回転,0|360"))
        counts = [
            len(_param(item, name).keyframes) for name in ("rotation_x", "rotation_y", "rotation")
        ]
        assert counts == [60, 60, 2]
        assert tally.stopped == 0

    def test_an_endless_curve_handle_stays_finite(self) -> None:
        # 値がすべて有限でも、1e308 ほどの両側を行き来すると差が溢れて曲線が無限になる
        # 作品を開くときは無限の値を断るので、そのまま置くと保存できた作品を開き直せない
        # 曲線を求める入口で 2 の冪で割るので、溢れずに曲線のまま写せる
        huge = "17" + "0" * 307
        report = CompatibilityReport()
        value = animated_value(
            f"0,{huge},-{huge},補間移動,0", points=(0, 1, 2), log=report, label="X"
        )
        for keyframe in value.keyframes:
            assert math.isfinite(keyframe.value)
            if keyframe.control_points is not None:
                assert all(math.isfinite(part) for part in keyframe.control_points)

    def test_an_overflowing_slope_does_not_raise(self) -> None:
        # 値も差も有限でも、傾きに速さを掛ける途中で溢れると、差の多項式の根を求める所で落ちた
        # （PR #669 の CodeRabbit の指摘） 落とさずに有限のキーへ写す
        big = "8" + "0" * 307
        report = CompatibilityReport()
        value = animated_value(
            f"-{big},{big},-{big},補間移動,0", points=(0, 60, 120), log=report, label="X"
        )
        assert value.keyframes
        for keyframe in value.keyframes:
            assert math.isfinite(keyframe.value)
            if keyframe.control_points is not None:
                assert all(math.isfinite(part) for part in keyframe.control_points)

    def test_curve_pieces_come_out_of_the_budget(self) -> None:
        # 中間点の区間を区切って足すベジェの点も、読み込みの焼く枠から取る 枠に入らなければ
        # 区切らずに中間点を直線で結び、記録に残す（PR #669 の CodeRabbit の指摘）
        report = CompatibilityReport()
        with bake_budget(5) as tally:
            value = animated_value(
                "-300,300,-300,補間移動,0", points=(0, 20, 59), log=report, label="X"
            )
        assert len(value.keyframes) == 3
        assert all(keyframe.control_points is None for keyframe in value.keyframes)
        assert any("補間移動の区切りが焼く枠に入らない" in text for text in report.lines())
        assert tally.left == 5

    def test_curve_pieces_that_fit_are_taken_from_the_budget(self) -> None:
        # 足したベジェの点を枠から取らないと、区切りの多い作品が枠を越えて保存の上限まで膨らむ
        report = CompatibilityReport()
        with bake_budget(1000) as tally:
            value = animated_value(
                "-300,300,-300,補間移動,0", points=(0, 20, 59), log=report, label="X"
            )
        # 数えるのは中間点のほかに足したキーだけ 中間点のキーは区切らなくても打つ
        added = len(value.keyframes) - 3
        assert added > 2
        assert tally.left == 1000 - added
        assert tally.curves == sum(
            keyframe.control_points is not None for keyframe in value.keyframes
        )

    def test_still_segments_are_not_counted_as_added_points(self) -> None:
        # 0,0,1 は始めの区間が止まったまま、足すキーは次の区間を区切った分だけ 止まった
        # 区間のキーまで数えると、ちょうどの枠で直線になり、フレーム 40 が 0.210 から 0.333 へ
        # 変わった（PR #669 の CodeRabbit の指摘）
        report = CompatibilityReport()

        def read() -> AnimatedValue:
            return animated_value("0,0,1,補間移動,0", points=(0, 30, 60), log=report, label="X")

        added = len(read().keyframes) - 3
        with bake_budget(added) as tally:
            value = read()
        assert any(keyframe.control_points is not None for keyframe in value.keyframes)
        assert float(value.at(40)) == pytest.approx(0.210, abs=0.002)
        assert not report.missing
        assert tally.left == 0

    @pytest.mark.parametrize("size", [0.01, 1.0, 20.0, 600.0])
    def test_a_small_curve_is_as_close_as_a_large_one(self, size: float) -> None:
        """差の上限を画素で決めたままだと、秒や倍率の項目が粗い曲線になる 音量フェード の
        イン 0.20,0.90,0.40 で音の大きさが AviUtl2 から 0.039 ずれた"""
        line = ",".join(str(part * size) for part in (0.2, 0.9, 0.4)) + ",補間移動,0"
        value = animated_value(line, points=(0, 10, 29), log=CompatibilityReport(), label="イン")
        wanted = [self._formula((0.2, 0.9, 0.4), (0, 10, 29), frame) for frame in range(30)]
        gaps = [abs(value.at(f) / size - number) for f, number in enumerate(wanted)]
        assert max(gaps) <= 0.7 / 500

    def test_dropped_pieces_still_spend_the_curve_room(self) -> None:
        # 枠に入らずに捨てた区切りも、確かめた手間は補間移動の枠から引く 引かないと、次の行や
        # オブジェクトで同じ計算を何度でも繰り返せる（PR #669 の CodeRabbit の指摘）
        # 回転や反復移動を焼いてみる枠からは引かない（後ろの物の回転が止まらないように）
        line = ",".join("600" if index % 2 else "0" for index in range(61)) + ",補間移動,0"
        report = CompatibilityReport()
        with bake_budget() as tally:
            tally.curve_work = 3000
            scratch = tally.scratch
            value = baked_object(
                lambda log: animated_value(line, points=tuple(range(61)), log=log, label="X"),
                report,
            )
        # 枠に入らずに区切りを捨て、中間点を直線で結んだ それでも確かめた手間は引いている
        assert all(keyframe.control_points is None for keyframe in value.keyframes)
        assert any("補間移動の区切りが焼く枠に入らない" in text for text in report.lines())
        assert tally.curve_work < 3000
        assert tally.scratch == scratch

    @staticmethod
    def _formula(values: tuple[float, ...], frames: tuple[int, ...], frame: float) -> float:
        """大きい値の式の値 2 の冪で割って求めてから戻す（割っても形は変わらない）"""
        track = _HokanTrack.build(tuple(math.ldexp(value, -1024) for value in values), frames)
        assert track is not None
        return math.ldexp(track.at(frame)[0], 1024)

    @pytest.mark.parametrize(
        ("values", "frames"),
        [
            # 振れ幅（2e308）が溢れて上限が無限になり、4.73e305 ずれた曲線を記録なしで返した
            ((-1e308, -5e307, 0.0, 5e307, 1e308), (0, 60, 120, 180, 240)),
            # 3 x 差が溢れて縦の制御点が (0, 1) になり、フレーム 90 が 1.25e307（式は 1.417e307）
            ((-1e307, 0.0, 8e307, 9e307), (0, 75, 135, 210)),
        ],
    )
    def test_huge_values_follow_the_formula(
        self, values: tuple[float, ...], frames: tuple[int, ...]
    ) -> None:
        # 値の大きさごとに演算の順を変えても、別の式で溢れが残る 入口で 2 の冪で割ってまとめて
        # 閉じる（PR #669 の CodeRabbit の指摘）
        line = ",".join(_plain(value) for value in values) + ",補間移動,0"
        report = CompatibilityReport()
        value = animated_value(line, points=frames, log=report, label="X")
        # 上限は振れ幅（2e308 は無限になるので 1e308 の 2 倍）の 100 万分の 1
        limit = 1e-6 * 1e308 * 2.0
        for step in range(frames[-1] * 4 + 1):
            at = step / 4.0
            assert abs(float(value.at(at)) - self._formula(values, frames, at)) <= limit
        assert not report.missing

    def test_a_restored_overflow_becomes_a_line(self) -> None:
        # 割った値を 2 の冪で戻すとき、組の相手のせいで行き過ぎた途中の値が数の上限を越えて
        # 例外で読み込みが止まった（PR #669 の CodeRabbit の指摘） 記録つきの直線にする
        across = ",".join(_plain(value) for value in (1e308, 1.79e308, 1.79e308)) + ",補間移動,3"
        down = ",".join(_plain(value) for value in (0.0, 0.0, 1e308)) + ",補間移動,3"
        group = (across, down, "0")
        report = CompatibilityReport()
        value = animated_value(
            across, points=(0, 30, 60), log=report, label="X", group=group, axis=0
        )
        assert len(value.keyframes) == 3
        assert all(math.isfinite(keyframe.value) for keyframe in value.keyframes)
        assert any("直線にした" in text for text in report.lines())

    @staticmethod
    def _load(bodies: list[str]) -> tuple[list[MappedObject], BakeTally, CompatibilityReport]:
        """``bodies`` を 1 回の読み込みとして順に写す"""
        report = CompatibilityReport()
        items: list[MappedObject] = []
        with bake_budget() as tally:
            for body in bodies:
                item = map_object(parse_exo(body).objects[0], RATE, report=report)
                assert item is not None
                items.append(item)
        return items, tally, report

    @pytest.mark.parametrize("curve_budget", [None, 3000])
    def test_curves_do_not_use_up_the_room_for_spins(
        self, monkeypatch: pytest.MonkeyPatch, curve_budget: int | None
    ) -> None:
        # 補間移動の区切りを確かめる手間は、回転や反復移動を焼いてみる枠と分けて数える
        # 同じ枠から引くと、補間移動の多い読み込みで枠が尽き、後ろの回転が先頭の値で止まった
        # （PR #669 の CodeRabbit の指摘） 補間移動の枠が尽きても、その先の補間移動を直線にする
        # だけで、回転は並べる順によらず main と同じに焼ける
        from sashimono.compat.aviutl import motion

        monkeypatch.setattr(motion, "_SCRATCH_BUDGET", 1000)
        if curve_budget is not None:
            monkeypatch.setattr(motion, "_CURVE_BUDGET", curve_budget, raising=False)
        moving = _object("X=-300,300,-300,補間移動,0", frame="0,20,59")
        spinning = _spin_filter("0,100,回転,0|360")
        for bodies, spun in (([moving] * 8 + [spinning], -1), ([spinning] + [moving] * 8, 0)):
            items, tally, report = self._load(bodies)
            assert tally.stopped == 0
            assert len(_param(items[spun], "rotation_x").keyframes) == 60
            lined = any("補間移動の区切りが焼く枠に入らない" in text for text in report.lines())
            assert lined == (curve_budget is not None)

    def test_curves_go_straight_before_spins_stop(self) -> None:
        # 焼いた点（回転 フィルタの 122 点）だけなら枠に入るのに、補間移動を区切って足す点と
        # 合わせると越える物は、まず補間移動を直線へ戻す 回る動きを先頭の値で止めると、
        # main で動いていた物を失う（PR #669 の CodeRabbit の指摘）
        body = _object("X=-300,300,-300,補間移動,0", frame="0,20,59") + (
            "[Object.2]\neffect.name=回転\nX=0,100,回転,0|360\nY=0,100,回転,0|360\n"
            "Z=0,100,回転,0|360\n"
        )
        item, report, tally = _in_budget(None, body)
        spun = len(_param(item, "rotation_x").keyframes)
        item, report, tally = _in_budget(spun * 2 + 4, body)
        assert tally.stopped == 0
        assert len(_param(item, "rotation_x").keyframes) == spun
        # 回転 フィルタも pos_x を持つ変形なので、標準描画の変形（最後の物）を見る
        moving = _animated(
            [effect.params["pos_x"] for effect in item.clip.effects if "pos_x" in effect.params][-1]
        )
        assert len(moving.keyframes) == 3
        assert any("補間移動の区切りが焼く枠に入らない" in text for text in report.lines())

    def test_a_tiny_step_keeps_finite_handles(self) -> None:
        # ごく小さい差（5e-324）で割る所があっても、制御点は有限のまま（PR #647 の指摘）
        tiny = "0." + "0" * 323 + "5"
        report = CompatibilityReport()
        value = animated_value(f"0,{tiny},1,補間移動,0", points=(0, 1, 2), log=report, label="X")
        for keyframe in value.keyframes:
            if keyframe.control_points is not None:
                assert all(math.isfinite(part) for part in keyframe.control_points)


class TestMeasuredScriptMoves:
    """AviUtl2 v2.1.6a に描かせて決まりを測ったスクリプトの移動方法（#460 の 5 回目 f5mv）"""

    def test_a_repeating_move_swings_on_a_cosine(self) -> None:
        # 反復移動は始めと終わりの間を余弦の形で往復し、設定値（15）のフレームで端へ着く
        # 60fps でも 30fps でも同じフレーム数だった 止めると往復する字幕や飾りが動かない
        params, report = _transform("X=-300,300,反復移動,0|15")
        moving = _animated(params["pos_x"])
        assert float(moving.at(0)) == -300.0
        assert float(moving.at(15)) == pytest.approx(300.0)
        assert float(moving.at(30)) == pytest.approx(-300.0)
        # 3 フレーム目は AviUtl2 で -243.5（余弦の形）
        assert float(moving.at(3)) == pytest.approx(-242.7, abs=1.0)
        assert not report.missing

    def test_a_move_by_amount_adds_the_last_value_each_frame(self) -> None:
        # 移動量指定は 1 フレームごとに終わりの値ずつ進む（-300 から 3 フレームで 600）
        params, report = _transform("X=-300,300,移動量指定,0")
        moving = _animated(params["pos_x"])
        assert float(moving.at(3)) == pytest.approx(600.0)
        assert not report.missing

    def test_a_random_move_stays_in_its_range_and_repeats(self) -> None:
        # ランダム移動は範囲の中をさまよう 乱数の作り方は公開されていないので統計で合わせる
        # 同じ行は何度読んでも同じ動きにしないと、プレビューと書き出しで絵が変わる
        first, report = _transform("X=-300,300,ランダム移動,0|15")
        second, _ = _transform("X=-300,300,ランダム移動,0|15")
        moving = _animated(first["pos_x"])
        values = [float(moving.at(frame)) for frame in range(60)]
        assert all(-300.0 <= value <= 300.0 for value in values)
        assert max(values) - min(values) > 100.0
        assert values == [float(_animated(second["pos_x"]).at(frame)) for frame in range(60)]
        assert not report.missing

    def test_a_script_move_with_midpoints_is_recorded(self) -> None:
        # 中間点つきの書き方は測っていない 写さずに数える
        params, report = _transform("X=10,100,300,反復移動,0|15", frame="0,20,59")
        assert _animated(params["pos_x"]) == AnimatedValue(10.0)
        assert any("中間点つき" in line for line in report.lines())

    def test_a_tiny_period_is_recorded_without_filling_memory(self) -> None:
        # 周期がごく短いと折り返し点が数千万になり、読み込みがメモリを使い切って止まる
        # （PR #590 の CodeRabbit の指摘） 写さずに数えて先頭の値で止める
        params, report = _transform("X=-300,300,反復移動,0|0.000001")
        assert _animated(params["pos_x"]) == AnimatedValue(-300.0)
        assert any("細かすぎる" in line for line in report.lines())

    def test_a_long_move_keeps_moving_to_the_end(self) -> None:
        # 長い物は区切りの点だけを打つ 周期の途中で終わる最後の区間に点が無いと、最後の
        # 区切りの値で止まって残りが動かない（PR #590 の CodeRabbit の指摘）
        params, _ = _transform("X=-300,300,反復移動,0|3000", frame="0,4000")
        moving = _animated(params["pos_x"])
        # 3000 フレームで 300 に着き、3999 フレームは戻る途中（余弦で 150 ほど）
        assert float(moving.at(3000)) == pytest.approx(300.0)
        assert float(moving.at(3999)) == pytest.approx(150.0, abs=5.0)

    def test_retiming_keeps_the_period_and_the_speed_in_seconds(self) -> None:
        # 30fps のシーンを 60fps の作品へ置くと、15 フレームの周期は 30 フレーム、
        # 1 フレームに 300 の移動量は 150 になる そのままだと往復と進む速さが 2 倍になる
        assert retimed_line("-300,300,反復移動,0|15", 2.0) == "-300,300,反復移動,0|30"
        assert retimed_line("-300,300,ランダム移動,0", 2.0) == "-300,300,ランダム移動,0|30"
        assert retimed_line("-300,300,移動量指定,0", 2.0) == "-300,150,移動量指定,0"
        # ほかの行は区間の換算だけで合う
        assert retimed_line("0,300,直線移動,0", 2.0) == "0,300,直線移動,0"


class TestTheObjectSpan:
    def test_a_middle_point_does_not_shorten_the_object(self) -> None:
        # ``frame=244,333,423`` の 2 つ目を終了として読んでいた
        document = parse_exo(_object("X=0", frame="244,333,423"))
        obj = document.objects[0]
        assert (obj.start, obj.end) == (244, 423)
        assert obj.duration == 180
        assert obj.relative_points() == (0, 89, 179)

    def test_without_a_middle_point_the_points_are_the_two_ends(self) -> None:
        # 中間点の無いオブジェクトで両端が取れないと、X=0,300 のような 2 つの値の動きが
        # 中間点と数が合わないとして止まる
        document = parse_exo(_object("X=0", frame="0,59"))
        assert document.objects[0].relative_points() == (0, 59)


class TestPlayback:
    def test_the_playback_range_becomes_the_source_position(self) -> None:
        # 実物の書き方 ``再生位置=0.967,6.151,再生範囲,0`` 値は秒
        body = """[Object]
frame=0,310
[Object.0]
effect.name=動画ファイル
再生位置=0.967,6.151,再生範囲,0
再生速度=200.00
ファイル=D:/録画先/a.mp4
[Object.1]
effect.name=映像再生
X=0.00
"""
        report = CompatibilityReport()
        item = map_object(parse_exo(body).objects[0], RATE, report=report)
        assert item is not None
        assert item.clip.source_in == Fraction(967, 1000)
        assert item.clip.speed == Fraction(2)
        # 再生範囲の 2 つの値は切り出しの始めと終わりで、動きではない
        # 動きとして数えると、普通のクリップまで未対応の記録で埋まる
        assert not any("再生位置" in line for line in report.lines())

    def test_a_missing_speed_means_normal(self) -> None:
        # 再生速度の書かれていない動画が 1 倍以外で再生されるか、素材の頭から始まらない
        # テキストは速度を読まないので、動画ファイルの中身で再生速度と再生位置を省く
        # （#384 の CodeRabbit） テキストのままでは、動画の既定が崩れても既定の 1 倍で通る
        body = """[Object]
frame=0,59
[Object.0]
effect.name=動画ファイル
ファイル=D:/録画先/a.mp4
[Object.1]
effect.name=映像再生
X=0.00
"""
        item = map_object(parse_exo(body).objects[0], RATE, report=CompatibilityReport())
        assert item is not None
        assert item.clip.speed == Fraction(1)
        assert item.clip.source_in == Fraction(0)

    def test_a_changing_speed_is_recorded(self) -> None:
        # クリップの速度は 1 つしか持てない 黙って先頭へ固定すると気付けない
        body = """[Object]
frame=0,310
[Object.0]
effect.name=動画ファイル
再生位置=1.0,2.0,直線移動,0
再生速度=100.00,200.00,直線移動,0
ファイル=D:/a.mp4
[Object.1]
effect.name=映像再生
X=0.00
"""
        report = CompatibilityReport()
        item = map_object(parse_exo(body).objects[0], RATE, report=report)
        assert item is not None
        assert item.clip.speed == Fraction(1)
        assert any("変速" in line for line in report.lines())
        assert any("動く再生位置" in line for line in report.lines())

    def test_an_unknown_playback_method_is_recorded(self) -> None:
        # 知らない移動方法は中身が分からない 止めたことを残さないと気付けない
        body = """[Object]
frame=0,310
[Object.0]
effect.name=動画ファイル
再生位置=1.0,1.0,未知の再生,0
ファイル=D:/a.mp4
[Object.1]
effect.name=映像再生
X=0.00
"""
        report = CompatibilityReport()
        item = map_object(parse_exo(body).objects[0], RATE, report=report)
        assert item is not None
        assert any("動く再生位置" in line for line in report.lines())

    def test_a_playback_value_that_is_not_a_number_is_recorded(self) -> None:
        # 記録しないと、指定した速度が黙って 1 倍へ置き換わる
        body = """[Object]
frame=0,310
[Object.0]
effect.name=動画ファイル
再生速度=はやい
ファイル=D:/a.mp4
[Object.1]
effect.name=映像再生
X=0.00
"""
        report = CompatibilityReport()
        item = map_object(parse_exo(body).objects[0], RATE, report=report)
        assert item is not None
        assert item.clip.speed == Fraction(1)
        assert any("数として読めない" in line for line in report.lines())

    def test_a_still_script_playback_is_recorded(self) -> None:
        # 値が同じでもスクリプトの移動方法なら時間で変わりうる
        body = """[Object]
frame=0,310
[Object.0]
effect.name=動画ファイル
再生位置=100,100,回転,4|360
ファイル=D:/a.mp4
[Object.1]
effect.name=映像再生
X=0.00
"""
        report = CompatibilityReport()
        item = map_object(parse_exo(body).objects[0], RATE, report=report)
        assert item is not None
        assert any("動く再生位置" in line for line in report.lines())


class TestTheOldReaders:
    def test_number_falls_back_to_the_first_value(self) -> None:
        # 以前はここで既定値へ落ちて、動きの付いた項目が黙って消えていた
        document = parse_exo(_object("X=0,300,直線移動,0"))
        draw = document.objects[0].find("標準描画")
        assert draw is not None
        assert draw.number("X") == 0.0
        assert draw.motion("X") is not None


def test_a_value_without_points_stays_still() -> None:
    # 区間が 1 フレームだと置き場が無い 先頭の値で止める
    report = CompatibilityReport()
    value = animated_value("0,300,直線移動,0", points=(0,), log=report, label="試し")
    assert value == AnimatedValue(0.0)


class TestTheThingsThatUsedToBreak:
    def test_a_draw_without_opacity_stays_opaque(self) -> None:
        # 透明度が書かれていない描画設定で、既定値 0 をそのまま不透明度にしていた
        item, _ = _mapped("X=100")
        assert item.clip.opacity == AnimatedValue(1.0)

    def test_a_one_frame_object_does_not_crash(self) -> None:
        # 同じフレームに 2 つキーフレームを置くと AnimatedValue が例外を出す
        params, report = _transform("X=10,300,直線移動,0", frame="5,5")
        assert _animated(params["pos_x"]) == AnimatedValue(10.0)
        assert any("中間点と値の数が合わない" in line for line in report.lines())

    def test_points_that_go_backwards_are_refused(self) -> None:
        # 断らないと同じフレームへ 2 つキーフレームが並び、AnimatedValue が例外を出す
        params, _ = _transform("X=10,20,30,直線移動,0", frame="10,20,15")
        assert _animated(params["pos_x"]) == AnimatedValue(10.0)

    def test_a_value_that_is_not_a_number_is_recorded(self) -> None:
        # 既定値へ置き換えたことを残さないと、設定が消えたことに気付けない
        params, report = _transform("X=10\n拡大率=おかしな値")
        assert _animated(params["scale"]) == AnimatedValue(100.0)
        assert any("数として読めない値" in line for line in report.lines())

    def test_a_still_expression_is_still_recorded(self) -> None:
        # 値が同じでも、式なら時間で変わりうる
        _, report = _transform("X=100,100,瞬間移動,8|100+time*10")
        assert any("参照式" in line for line in report.lines())

    def test_a_track_value_is_clamped_to_its_range(self) -> None:
        # 範囲の外の値をそのまま持つと、エフェクトの仕様と食い違う
        report = CompatibilityReport()
        document = parse_exo(
            """[Object]
frame=0,59
[Object.0]
effect.name=テキスト
テキスト=あ
[Object.1]
effect.name=ぼかし
範囲=0,100000,直線移動,0
"""
        )
        item = map_object(document.objects[0], RATE, report=report)
        assert item is not None
        blur = next(effect for effect in item.clip.effects if effect.kind == "blur")
        radius = blur.params["radius"]
        assert isinstance(radius, AnimatedValue)
        assert radius.at(59) < 100000


class TestHowValuesReachTheSpec:
    """動きを読めるのはトラックバーだけ ほかは元の文字列のまま渡す"""

    def test_a_track_becomes_an_animated_value(self) -> None:
        # ここが壊れると、動きを読めずに数値 1 つ（か既定値）へ落ちる
        spec = TrackSpec("radius", "範囲", 0, 100, 10)
        value = _spec_value(spec, "0,50,直線移動,0", (0, 59), CompatibilityReport(), "試し")
        assert isinstance(value, AnimatedValue)
        assert value.at(59) == 50.0

    def test_a_check_keeps_its_text(self) -> None:
        # AnimatedValue に包むと coerce が型違いとして既定値（False）へ落とし、
        # スクリプトのチェック項目が指定と逆になる
        spec = CheckSpec("bold", "太字", default=False)
        value = _spec_value(spec, "true", (0, 59), CompatibilityReport(), "試し")
        assert value == "true"
        assert spec.coerce("true") is True

    def test_a_select_keeps_its_text(self) -> None:
        # 包むと選択肢が既定値（linear）に戻り、形が別物になる
        spec = SelectSpec("shape", "形状", (("linear", "線形"), ("radial", "円形")), "linear")
        value = _spec_value(spec, "radial", (0, 59), CompatibilityReport(), "試し")
        assert value == "radial"
        assert spec.coerce("radial") == "radial"


class TestClaimedPoints:
    @pytest.mark.parametrize("kind", [BakeTally, _Trial])
    def test_every_count_is_given_back_or_not(self, kind: type) -> None:
        """枠の欄を足して書き忘れると、捨てた物の分が戻らないまま減り、後ろの動きが理由なく止まる"""
        kept, spent = _KEPT_COUNTS[kind], _SPENT_COUNTS[kind]
        assert not kept & spent
        assert kept | spent == {item.name for item in dataclasses.fields(kind)}

    def test_dropping_over_and_over_runs_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """作っては捨てる手間をどの枠からも引かないと、制御の多いファイルで読み込みが終わらない"""
        monkeypatch.setattr("sashimono.compat.aviutl.motion._SCRATCH_BUDGET", 25)
        log, taken = CompatibilityReport(), 0
        with bake_budget(10) as tally:
            while take_keyframes(0, log, "") and has_room(10) and taken < 100:
                with claimed_points() as claim:
                    assert take_keyframes(10, log, "試し")
                    taken += 10
                    claim.drop()
        # 手間の 25 点と、戻せなくなるまでの出力の枠 10 点の内
        assert taken == 30
        assert (tally.left, tally.scratch, tally.baked) == (5, 0, 0)

    def test_a_dropped_curve_leaves_the_room_for_spins(self) -> None:
        """曲線を捨てただけで焼いてみる枠が減ると、補間移動の多い読み込みで後ろの回転が止まる"""
        line = "-300,300,-300,補間移動,0"

        def build(log: CompatibilityReport) -> AnimatedValue:
            return animated_value(line, points=(0, 20, 59), log=log, label="X")

        with bake_budget() as tally:
            left, scratch, work = tally.left, tally.scratch, tally.curve_work
            for copied in (False, True):
                with claimed_points() as claim:
                    value = baked_object(build, CompatibilityReport())
                    if copied:
                        count = len(value.keyframes)
                        assert take_keyframes(count, CompatibilityReport(), "写し", curved=True)
                    claim.drop()
                assert (tally.left, tally.scratch, tally.baked) == (left, scratch, 0)
                assert tally.curves == 0
                # 手間は補間移動の枠から引いたまま
                assert tally.curve_work < work
                work = tally.curve_work

    def test_dropping_while_trying_gives_the_output_back(self) -> None:
        """試しの間に捨てた点を残る点に数えると、実際には入るオブジェクトが止まる"""

        def build(log: CompatibilityReport) -> bool:
            with claimed_points() as claim:
                assert take_keyframes(8, log, "捨てる")
                claim.drop()
            return take_keyframes(8, log, "残す")

        with bake_budget(10) as tally:
            before = tally.scratch
            assert baked_object(build, CompatibilityReport())
        assert (tally.left, tally.baked) == (2, 8)
        # 手間は捨てた分も引いたまま
        assert before - tally.scratch == 16


class TestVaries:
    """値を 1 つに決めてよいかの判定（``Motion.varies``）"""

    METHODS = ("", "移動無し", *_INTERPOLATIONS, *sorted(_SCRIPTED), "回転", "知らない移動方法")
    VALUES = ((0.0,), (5.0,), (0.0, 0.0), (5.0, 5.0), (5.0, 5.0, 5.0), (0.0, 5.0), (5.0, 0.0, 5.0))

    def test_only_what_really_moves_differs_from_the_old_rule(self) -> None:
        """判定を広げすぎると、動かない項目まで未対応に数えられ、AviUtl1 の読み込みで形が変わる
        前の判定は「違う値があるか、参照式かスクリプトの旗があるか」だけだった"""
        differ = {
            (method, flags, values)
            for method in self.METHODS
            for flags in range(16)
            for values in self.VALUES
            if Motion(values, method, flags).varies
            != (len(set(values)) > 1 or bool(flags & (4 | 8)))
        }
        # 移動量指定 は同じ値でも 1 フレームに 5 ずつ進む 違うのは旗の無い行だけ
        assert differ == {("移動量指定", flags, (5.0, 5.0)) for flags in range(4)}

    @pytest.mark.parametrize("flags", range(4))
    def test_a_line_said_to_be_still_is_still(self, flags: int) -> None:
        """固定と見た行が実際には動くと、動きを止めたことが記録に残らない"""
        for method, values in itertools.product(self.METHODS, self.VALUES):
            motion = Motion(values, method, flags)
            line = ",".join([*(str(value) for value in values), *([method] if method else [])])
            made = animated_value(
                f"{line},{flags}" if method else line,
                points=(0, 10, 20)[:: 2 if len(values) < 3 else 1],
                log=CompatibilityReport(),
                label="",
            )
            moved = len({made.at(frame) for frame in range(21)}) > 1
            assert not moved or motion.varies, (method, values)

    @pytest.mark.parametrize(
        ("partner", "turns"),
        [
            ("0,100,回転,0", True),
            ("50,50,回転,0", False),
            ("0,100,直線移動,0", False),
            ("0", False),
        ],
    )
    def test_an_equal_spin_moves_only_with_its_partner(self, partner: str, turns: bool) -> None:
        """相手を見ないと、写していない X が円を描くことが記録に残らない 相手が回らない時まで
        数えると、動かない 0 が未対応に並ぶ"""
        line = "0,0,回転,0"
        group = (line, partner, "0")
        made = animated_value(
            line, points=(0, 60), log=CompatibilityReport(), label="", group=group
        )
        assert (max(abs(made.at(frame)) for frame in range(61)) > 1.0) == turns
        assert turned_by_partner(line, group, 0) == turns
        report = CompatibilityReport()
        entry = ExoEntry("知らない効果", {"X": line, "Y": partner, "Z": "0"})
        _note_dropped(entry, set(), report)
        assert any(text.startswith("知らない効果の項目: X") for text in report.missing) == turns

    @pytest.mark.parametrize("method", ["反復移動", "ランダム移動", "回転"])
    def test_a_repeat_between_equal_values_reads_as_a_still_line(self, method: str) -> None:
        """動く物と見ると、AviUtl1 の動かない 拡大率 Z と 中心の位置を変更 が未対応に数えられ、
        簡易変形が 1 組目と 2 組目の間の形になる"""
        corners = ",".join(["-150,-150,150,-150,150,150,-150,150"] + ["0"] * 8)

        def read(tail: str) -> tuple[object, tuple[str, ...]]:
            filters = (
                f"_name=拡大率\n拡大率=100\nX=100\nY=100\nZ=100{tail and ',100' + tail}",
                "_name=クリッピング\n上=5\n下=0\n左=0\n右=0\n"
                f"中心の位置を変更=0{tail and ',0' + tail}",
                f"_name=簡易変形\n時間経過=50{tail and ',50' + tail}\n分割数=30\n座標={corners}",
            )
            blocks = ["_name=図形\nサイズ=100\ntype=1\ncolor=ffffff", *filters]
            blocks.append("_name=標準描画\nX=0.0\nY=0.0\nZ=0.0\n拡大率=100.00\n透明度=0.0")
            body = "".join(f"[0.{at}]\n{block}\n" for at, block in enumerate(blocks))
            document = parse_exo(
                "[exedit]\nwidth=640\nheight=360\nrate=60\nscale=1\nlength=60\n"
                f"[0]\nstart=1\nend=60\nlayer=1\n{body}"
            )
            assert document.generation == 1
            report = CompatibilityReport()
            item = map_object(document.objects[0], RATE, report=report)
            assert item is not None
            return [(effect.kind, effect.params) for effect in item.clip.effects], report.lines()

        effects, lines = read(f",{method},0")
        assert (effects, lines) == read("")
        assert not any("Z" in line for line in lines)
