"""パーティクル出力（``particle_output``）の動きと描き方（#595）

動きの決まりは AviUtl2 に描かせた絵から測った（``tools/aviutl_generator_probes.py``）
表（:func:`particle_table`）の数で動きを、実際の絵で置き方と重ね方を見る
"""

from __future__ import annotations

import dataclasses
import math
import random
from collections.abc import Callable, Iterator
from typing import Any

import numpy as np
import pytest

from sashimono.core.io import project_from_dict, project_to_dict
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    Interpolation,
    Keyframe,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import EffectDefinition, Pieces, TrackSpec, particle_output, registry
from sashimono.effects.definition import QuadMoment, Quads
from sashimono.effects.particle_output import MAX_DRAWN, PARTICLE_OUTPUT, particle_table
from sashimono.effects.sources import SHAPE
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.effects import QUAD_BATCH
from sashimono.engine.render import FrameRenderer

WIDTH, HEIGHT = 480, 480


def _moment(frame: int, *, duration: int = 600, scale: float = 1.0) -> QuadMoment:
    return QuadMoment(
        frame=frame,
        fps=60.0,
        duration=duration,
        scale=scale,
        reach=30.0 * scale,
        half_width=960.0 * scale,
        half_height=540.0 * scale,
    )


def _table(frame: int, moment: QuadMoment | None = None, **values: object) -> np.ndarray:
    effect = registry.require(PARTICLE_OUTPUT).create(
        **{"spread": 0.0, "rate": 10.0, "speed": 0.0, **values}  # type: ignore[arg-type]
    )
    return particle_table(effect.params, moment or _moment(frame))


def _keys(*points: tuple[int, float]) -> AnimatedValue:
    return AnimatedValue(points[0][1], tuple(Keyframe(frame, value) for frame, value in points))


class TestTable:
    """1 行が粒 1 つ (位置 xyz, 不透明度) (横の向き) (縦の向き) 新しい粒が先"""

    def test_particles_are_born_at_an_even_pace(self) -> None:
        """頭の 1 粒を 0 秒に出さないと、どの粒も 1 粒ぶん遅れて出る"""
        assert [len(_table(frame)) for frame in (0, 5, 6, 60)] == [1, 1, 2, 11]
        assert len(_table(60, rate=0.0)) == 0

    def test_a_particle_keeps_the_values_of_its_birth(self) -> None:
        """今の値で全部を描くと、放つ所を動かしたときに放った粒まで付いて来る"""
        table = _table(60, emitter_x=_keys((0, 0.0), (60, 600.0)))
        assert table[0, 0] == pytest.approx(600.0)
        assert table[-1, 0] == pytest.approx(0.0)
        assert table[5, 0] == pytest.approx(300.0)

    def test_speed_acceleration_and_gravity(self) -> None:
        """向き 0 は下、90 は左 加速度は向きに沿い、重力はいつも下 取り違えると横へ落ちる"""
        born_first = _table(60, speed=100.0, acceleration=40.0)[-1]
        assert born_first[0:2] == pytest.approx([0.0, -120.0], abs=1e-3)
        left = _table(60, speed=100.0, gravity=40.0, emit_angle=90.0)[-1]
        assert left[0:2] == pytest.approx([-100.0, -20.0], abs=1e-3)

    def test_a_life_ends_after_its_last_moment(self) -> None:
        """寿命ちょうどの粒はまだ居る（xpt_fade_life） 0 は消えない"""
        assert len(_table(60, lifetime=0.5)) == 6
        assert len(_table(599)) == 100

    def test_a_life_that_swells_between_two_frames_is_kept(self) -> None:
        """寿命の幅を整数のフレームだけで見ると、0.5 フレームに生まれて寿命の山に当たった粒を、
        まだ生きているのに飛ばす 山の無いフレームの幅（0.01 秒から 0.1 秒）で終わりと読む"""
        life = AnimatedValue(
            0.01,
            (
                Keyframe(0, 0.01, Interpolation.BEZIER, (1 / 3, 2.0, 2 / 3, 2.0)),
                Keyframe(1, 0.1),
            ),
        )
        # 1 秒 120 個 頭の 2 粒（0 と 0.5 フレーム）だけを放って止める
        table = _table(
            7,
            _moment(7, duration=60),
            rate=120.0,
            lifetime=life,
            stop_before=1.0 - 1.0 / 120.0,
        )
        assert life.at(0.5) > 0.12
        assert len(table) == 1

    def test_the_end_stops_new_particles(self) -> None:
        """終わりの前に放つのを止めないと、クリップの切れ目で粒が途中で消える"""
        moment = _moment(119, duration=120)
        assert len(_table(119, moment, stop_before=1.0)) == 11

    def test_size_fade_and_spin_follow_the_age(self) -> None:
        """年齢で変える分を落とすと、縮みも消えもしない粒になる"""
        oldest = _table(60, growth=-50.0, fade_speed=30.0, spin=90.0)[-1]
        assert oldest[3] == pytest.approx(0.7)
        # 時計回りに 90 度 絵の右は下を向く
        assert oldest[4:7] == pytest.approx([0.0, -0.5, 0.0], abs=1e-6)
        assert len(_table(60, growth=-200.0)) == 5

    def test_a_moving_rate_reorders_every_birth(self) -> None:
        """今の頻度で全部の粒の時刻が決まる（xpt_rate_moves） 足し上げると粒の数が違う"""
        rate = _keys((0, 5.0), (60, 40.0))
        assert len(_table(60, rate=rate)) == 41

    def test_following_the_path(self) -> None:
        """放つ向きの基準を動く向きにすると、右へ動く間は左へ 止まっている間の粒は飛ばない"""
        path = _keys((0, 0.0), (60, 600.0), (120, 600.0))
        table = _table(66, emitter_x=path, speed=100.0, follow_direction=True)
        born_moving, born_still = table[-1], table[0]
        assert born_moving[0:2] == pytest.approx([-110.0, 0.0], abs=1e-3)
        assert born_still[0:2] == pytest.approx([600.0, 0.0], abs=1e-3)
        # 絵の上が右を向く
        turned = _table(30, emitter_x=path, follow_rotation=True)[-1]
        assert turned[8:11] == pytest.approx([1.0, 0.0, 0.0], abs=1e-6)

    def test_random_places_stay_on_the_path(self) -> None:
        """道筋の時刻を乱数で選ぶ 値そのものを乱数にすると、曲がった道筋から外れる"""
        x, y = _keys((0, 0.0), (599, 500.0)), _keys((0, 0.0), (599, 250.0))
        table = _table(599, emitter_x=x, emitter_y=y, random_place=True)
        assert table[:, 1] == pytest.approx(table[:, 0] * 0.5, abs=1e-3)
        assert len(set(np.round(table[:, 0], 2))) > 90
        assert table[:, 0].std() == pytest.approx(500.0 / math.sqrt(12.0), rel=0.2)

    def test_a_particle_keeps_its_random_numbers(self) -> None:
        """フレームごとに引き直すと、飛んでいる粒がちらつく"""
        before = _table(60, spread=90.0, speed=60.0)[-1]
        after = _table(120, spread=90.0, speed=60.0)[-1]
        assert after[0:2] == pytest.approx(before[0:2] * 2.0, rel=1e-4)

    def test_tumbling_shrinks_the_pictures_like_a_random_turn(self) -> None:
        """一様な軸と角で回した四角の見える面積は平均 0.61 倍（AviUtl2 の 40 粒で 0.62）"""
        table = _table(599, tumble=True, rate=100.0)
        area = np.abs(table[:, 4] * table[:, 9] - table[:, 5] * table[:, 8])
        assert area.mean() == pytest.approx(0.61, abs=0.04)

    def test_tumbling_speed_is_random_up_to_the_given_one(self) -> None:
        """粒ごとの速さが同じだと、全部の粒がそろって裏返る"""
        still = _table(599, tumble=True)
        turned = _table(599, tumble=True, spin=360.0)
        assert not np.allclose(still[1:, 4:7], turned[1:, 4:7])
        # 生まれたばかりの粒は、どちらでも同じ向き
        born = _table(0, tumble=True), _table(0, tumble=True, spin=360.0)
        assert born[0] == pytest.approx(born[1])

    def test_each_particle_tumbles_at_its_own_speed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """乱数の速さを掛け忘れると、全部の粒が一番速い速さでそろって裏返る"""
        given = {4: 0.5, 5: 0.0, 6: 0.0}
        speeds = np.array([0.25, 1.0, 0.5])

        def fixed(index: np.ndarray, salt: int, seed: int) -> np.ndarray:
            return speeds[index] if salt == 7 else np.full(len(index), given.get(salt, 0.5))

        monkeypatch.setattr(particle_output, "_random", fixed)
        # 横の軸の周りに、2 秒前と 1 秒前と今生まれた粒が 1 秒 90 度までの速さで回る
        table = _table(120, rate=1.0, tumble=True, spin=90.0)
        turned = np.degrees(np.arctan2(np.abs(table[:, 10]), table[:, 9]))
        # 新しい粒から 今（0 度）・1 秒 x 90 度・2 秒 x 22.5 度
        assert turned == pytest.approx([0.0, 90.0, 45.0], abs=1e-3)

    def test_far_away_particles_are_not_drawn(self) -> None:
        """寿命の無い粒は画面の外へ出ても残る 描く数から外さないと、上限が見えない粒で埋まる"""
        table = _table(599, speed=2000.0)
        assert len(table) < 10

    def test_the_newest_particles_survive_the_limit(self) -> None:
        """上限を越えて古い粒を残すと、放つ所から粒が出なくなる"""
        table = _table(599, rate=2000.0, emitter_x=_keys((0, 0.0), (599, 599.0)))
        assert len(table) == MAX_DRAWN
        assert table[0, 0] == pytest.approx(599.0, abs=0.1)

    def test_stopped_particles_outlast_the_limit(self) -> None:
        """放たなかった粒まで上限に数えると、放つのを止めた後に残る粒が途中で全部消える"""
        for frame in (120, 35 * 60, 3599):
            moment = _moment(frame, duration=3600)
            table = _table(frame, moment, rate=2000.0, stop_before=59.0)
            assert len(table) == 2001

    def test_lasting_particles_outlast_short_ones(self) -> None:
        """後から放つ短い寿命の粒で上限が埋まると、まだ寿命の残る古い粒が消える"""
        life = AnimatedValue(100.0, (Keyframe(0, 100.0, Interpolation.HOLD), Keyframe(60, 0.1)))
        table = _table(3599, _moment(3599, duration=3600), rate=2000.0, lifetime=life)
        assert len(table) == 2000 + 200

    def test_keys_of_the_same_rate_change_nothing(self) -> None:
        """寿命が跳ぶ境目の粒が、頻度に同じ値のキーを足しただけで消えると、点滅して見える"""
        hold = Interpolation.HOLD
        for rate in (120.0, 70.0, 33.3):
            for jump in (123, 41, 97):
                keys = (Keyframe(0, 0.01, hold), Keyframe(jump, 1.0, hold))
                values: dict[str, Any] = {
                    "lifetime": AnimatedValue(0.01, keys),
                    "emitter_x": _keys((0, 0), (9, 9)),
                }
                for frame in (jump + 1, 130):
                    still = _table(frame, rate=rate, **values)
                    keyed = _table(frame, rate=_keys((0, rate), (599, rate)), **values)
                    assert np.array_equal(still, keyed), (rate, jump, frame)
        # 粒 246 はちょうど 123 フレーム目に生まれ、1 秒の寿命を読む
        life = AnimatedValue(0.01, (Keyframe(0, 0.01, hold), Keyframe(123, 1.0, hold)))
        assert len(_table(130, rate=120.0, lifetime=life)) == 15

    def test_an_enormous_rate_keeps_drawing(self) -> None:
        """粒の番号が 64 ビットに収まらないと、1 枚も描けずに書き出しが止まる"""
        for rate in (1e7, 1e29, _keys((0, 0.0), (599, 1e29))):
            assert len(_table(300, rate=rate)) == 4096

    def test_the_ranges_are_read_as_they_are_drawn(self) -> None:
        """見積もりの読み方が描く側と違うと、切られた粒の記録が漏れるか、余計な記録が出る"""
        for spec in registry.require(PARTICLE_OUTPUT).parameters:
            if not isinstance(spec, TrackSpec):
                continue
            for level in (0.0, -3.0, 9e8, 1e9, 1e12, -1e12, 1e30, 1.1e30, math.inf, math.nan):
                value = AnimatedValue(level)
                params = registry.require(PARTICLE_OUTPUT).create().params | {spec.name: value}
                births = particle_output._Births(params, _moment(0))
                if spec.name in ("rate", "stop_before", "seed"):
                    drawn = spec.scaled_at(value, 0, 1.0)
                else:
                    births._place(np.zeros(1, dtype=np.int64))
                    drawn = float(births.at_birth(spec.name)[0])
                assert particle_output.drawn_range(spec.name, value) == (drawn, drawn), spec.name

    def test_a_very_long_clip_keeps_its_numbers_small(self) -> None:
        """頻度だけで止めると、時刻との積が 64 ビットを越えて、長い作品の後ろが描けない"""
        length = 1_000_000_000
        for frame in (0, 900_000_000, length - 1):
            moment = dataclasses.replace(_moment(frame, duration=length), fps=1.0)
            # 動く項目は番号の区間の終わりまで引く
            table = _table(frame, moment, rate=1e30, emitter_x=_keys((0, 0.0), (length, 9.0)))
            assert len(table) == (4096 if frame else 1)
            newest = particle_output.highest_rate(length, 1.0) * frame
            assert newest + particle_output._BLOCK < 2**53

    def test_dying_together_costs_the_same_in_a_long_clip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """寿命が時刻と同じ速さで減ると全部が同時に消える 1 粒ずつ調べると、1 時間の作品で
        1 フレームが 10 秒を越え、飛んだ先の表示と書き出しが待たされる"""
        asked = [0]
        original = AnimatedValue.at

        def counting(self: AnimatedValue, frame: float) -> float:
            asked[0] += 1
            return original(self, frame)

        monkeypatch.setattr(AnimatedValue, "at", counting)
        for start in (
            Keyframe(0, 0.0),
            Keyframe(0, 0.0, Interpolation.BEZIER, (1 / 3, 1 / 3, 2 / 3, 2 / 3)),
            Keyframe(0, 0.0, Interpolation.EASE_IN, curve="linear"),
            Keyframe(0, 0.0, Interpolation.EASE_IN_OUT),
            Keyframe(0, 0.0, Interpolation.EASE_OUT, curve="sine"),
        ):
            for seconds in (120, 3600, 36000):
                length = seconds * 60
                life = AnimatedValue(
                    keyframes=(
                        dataclasses.replace(start, value=seconds - 0.1),
                        Keyframe(length - 60, 0.9),
                    ),
                )
                for frame in (length // 3, length - 7, length - 1):
                    particle_output._walked.cache_clear()
                    asked[0] = 0
                    _table(
                        frame,
                        _moment(frame, duration=length),
                        rate=2000.0,
                        lifetime=life,
                        stop_before=1.0,
                    )
                    # 残る粒は 65536 個までなら 1 つずつ見る 2 分の作品でも放つ粒は 23 万個ある
                    assert asked[0] < 100_000, (life, frame)

    def test_a_curve_without_bounds_keeps_its_old_particles(self) -> None:
        """x が戻るベジェは寿命の幅を式で絞れない 調べる数で打ち切ると、消えた粒を見ただけで
        止まり、その先でまだ残る粒が 1 つも描かれない"""
        length = 240 * 60
        wild = Keyframe(0, 239.9, Interpolation.BEZIER, (-0.1, 1 / 3, 2 / 3, 2 / 3))
        life = AnimatedValue(keyframes=(wild, Keyframe(length - 60, 0.9)))
        moment = _moment(length - 1, duration=length)
        table = _table(length - 1, moment, rate=2000.0, lifetime=life, stop_before=1.0)
        assert len(table) == 4096

    def test_the_living_are_the_same_as_by_counting_all(self) -> None:
        """幅で飛ばす所を間違えると、寿命の残る粒が消えるか、消えた粒が残る"""

        class Counted(particle_output._Births):
            """飛ばさずに、放った粒の全部を 1 つずつ見る"""

            def _alive(self, newest: int) -> np.ndarray:
                self._place(np.arange(newest, -1, -1, dtype=np.int64))
                lives = self.at_birth("lifetime")
                kept: np.ndarray = self.index[(lives <= 0.0) | (self.age <= lives + 1e-6)]
                return kept[: particle_output._MAX_ALIVE]

        chooser = random.Random(675)
        shapes: list[dict[str, Any]] = [
            {"interpolation": Interpolation.LINEAR},
            {"interpolation": Interpolation.HOLD},
            {"interpolation": Interpolation.EASE_IN_OUT},
            {"interpolation": Interpolation.EASE_IN, "curve": "back"},
            {"interpolation": Interpolation.EASE_OUT, "curve": "elastic"},
            {"interpolation": Interpolation.EASE_IN_OUT, "curve": "jump"},
        ]
        partly = 0
        for number in range(250):
            length = chooser.choice((60, 600, 1800))
            frames = sorted(chooser.sample(range(-20, length + 20), chooser.randint(1, 4)))
            # 同じ時刻に消える寿命と、消えない粒（0 と壊れた数）の混ざる寿命
            ending = chooser.uniform(0.3, 1.2) * length / 60.0
            keys = []
            for frame in frames:
                shape = chooser.choice(shapes)
                if chooser.random() < 0.3:
                    # 半分は x が 0..1 の外へ出て、幅を式で絞れない
                    across = chooser.choice(((0, 1), (-1, 2)))
                    points = tuple(chooser.uniform(*reach) for reach in (across, (-1, 2)) * 2)
                    if chooser.random() < 0.4:
                        # y が大きいと、解いた誤差が寿命の誤差に増える
                        far = chooser.choice((1e3, -1e3, 1e7, 1e308))
                        points = (chooser.choice((0.0, 1.0, points[0])), far, *points[2:])
                    shape = {"interpolation": Interpolation.BEZIER, "control_points": points}
                together = max(ending - frame / 60.0, 0.05)
                mixed = chooser.choice((0.0, -1.0, 0.05, 0.3, 2.0, 8.0, 1e10))
                keys.append(Keyframe(frame, together if number % 2 else mixed, **shape))
            effect = registry.require(PARTICLE_OUTPUT).create(
                rate=chooser.choice((7.3, 60.0, 700.0, 2000.0)),
                lifetime=AnimatedValue(keyframes=tuple(keys)),
                stop_before=chooser.choice((0.0, 0.0, 0.5, 1e40)),
            )
            for frame in (length - 1, chooser.randrange(length)):
                moment = _moment(frame, duration=length)
                found = particle_output._Births(effect.params, moment).index
                expected = Counted(effect.params, moment).index
                assert np.array_equal(found, expected), (number, frame)
                partly += 0 < len(expected) < expected[0] + 1 if len(expected) else 0
        # 一部だけが残る組が無ければ、この試験は何も見ていない
        assert partly > 100

    def test_only_the_living_particles_are_worked_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """先頭からの全部を引くと、長いクリップの後ろへ飛ぶだけで画面が何秒も固まる"""
        asked: list[float] = []
        original = AnimatedValue.at

        def counting(self: AnimatedValue, frame: float) -> float:
            asked.append(frame)
            return original(self, frame)

        monkeypatch.setattr(AnimatedValue, "at", counting)
        hour = 216_000
        for life in (0.1, _keys((0, 0.2), (hour, 0.05))):
            for scattered in (False, True):
                asked.clear()
                path = _keys((0, 0.0), (hour, 900.0))
                table = _table(
                    hour - 1,
                    _moment(hour - 1, duration=hour),
                    rate=2000.0,
                    lifetime=life,
                    emitter_x=path,
                    random_place=scattered,
                )
                assert 100 <= len(table) <= 201
                assert len(asked) < 10_000

    def test_jumping_shows_the_same_as_playing(self) -> None:
        """覚えた区間の使い回しで値がずれると、飛んだ先の絵が書き出しと変わる"""
        life = _keys((0, 3.0), (900, 0.5), (1800, 2.0))
        given = {
            "rate": 700.0,
            "lifetime": life,
            "emitter_x": _keys((0, -900.0), (700, 900.0), (1800, 0.0)),
            "speed": _keys((0, 10.0), (1800, 90.0)),
            "spread": 360.0,
        }

        def forget() -> None:
            particle_output._walked.cache_clear()
            particle_output._scattered.cache_clear()

        for scattered in (False, True):
            forget()
            played = {
                frame: _table(frame, _moment(frame, duration=1800), random_place=scattered, **given)
                for frame in range(0, 1800, 7)
            }
            for frame in (1799 // 7 * 7, 7 * 200, 7 * 3):
                forget()
                jumped = _table(
                    frame, _moment(frame, duration=1800), random_place=scattered, **given
                )
                assert np.array_equal(jumped, played[frame])

    def test_a_light_preview_scales_the_places_only(self) -> None:
        """画質を落としても粒の数は同じ 位置だけが合成の大きさに合わせて縮む"""
        full = _table(60, speed=100.0)
        half = _table(60, _moment(60, scale=0.5), speed=100.0)
        assert half[:, 0:3] == pytest.approx(full[:, 0:3] * 0.5)
        assert half[:, 3:] == pytest.approx(full[:, 3:])

    def test_a_broken_number_is_replaced(self) -> None:
        """壊れた数を頂点へ渡すと、粒がどこへ描かれるか決まらない"""
        effect = registry.require(PARTICLE_OUTPUT).create(rate=10.0)
        params = {**effect.params, "emitter_x": AnimatedValue(math.nan)}
        assert np.isfinite(particle_table(params, _moment(60))).all()


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


@pytest.fixture
def draw(gl: OffscreenGLContext) -> Callable[..., np.ndarray]:
    """白い 20 画素の四角を放って、``frame`` の絵の明るさを返す"""

    def run(
        frame: int,
        *,
        shape: str = "rect",
        size: float = 20.0,
        two_tone: bool = False,
        **values: object,
    ) -> np.ndarray:
        given = {"spread": 0.0, "rate": 10.0, "speed": 0.0, **values}
        effect = registry.require(PARTICLE_OUTPUT).create(**given)  # type: ignore[arg-type]
        source = SHAPE.create(shape=shape, width=size, height=size, color=(1.0, 1.0, 1.0, 1.0))
        # 右の半分を黒、左の半分を白で塗る（90 度は右が開始色）
        tones = registry.require("gradient").create(
            start_color=(0.0, 0.0, 0.0, 1.0), end_color=(1.0, 1.0, 1.0, 1.0), angle=90.0, span=1.0
        )
        project = _project(source_effects=(*((tones,) if two_tone else ()), effect), source=source)
        renderer = FrameRenderer(project, context=gl)
        try:
            return renderer.render(frame)[..., 0].astype(np.float64)
        finally:
            renderer.close()

    return run


def _project(*, source_effects: tuple[Effect, ...], source: object) -> Project:
    project = Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(60)))
    clip = Clip(timeline_start=0, duration=300, source=source, effects=source_effects)  # type: ignore[arg-type]
    track = Track(kind=TrackKind.VIDEO, clips=(clip,))
    return dataclasses.replace(
        project, timeline=dataclasses.replace(project.timeline, tracks=(track,))
    )


class TestDrawing:
    def test_a_trail_stays_where_it_was_left(self, draw: Callable[..., np.ndarray]) -> None:
        """放つ所を右へ動かすと、四角が並んで残る 全部が今の所へ重なると 1 つしか見えない"""
        image = draw(60, emitter_x=_keys((0, -200.0), (60, 200.0)))
        lit = image[HEIGHT // 2] > 127
        starts = np.flatnonzero(lit[1:] & ~lit[:-1])
        assert len(starts) == 11
        assert np.diff(starts) == pytest.approx(40.0, abs=1.0)

    def test_more_than_one_batch_is_drawn(self, draw: Callable[..., np.ndarray]) -> None:
        """uniform の配列は 64 枚で区切る 2 回目を描き忘れると、65 粒目から消える"""
        count = QUAD_BATCH + 20
        path = _keys((0, -210.0), (count, 210.0))
        image = draw(count, rate=60.0, emitter_x=path, size=3.0)
        lit = image[HEIGHT // 2] > 60
        assert len(np.flatnonzero(lit[1:] & ~lit[:-1])) == count + 1

    def test_older_particles_come_in_front(self, draw: Callable[..., np.ndarray]) -> None:
        """重なりは古い粒が手前 逆にすると、後から放った粒が前の粒を隠す"""
        # 左が明るく右が暗い素材を、右へ 60 画素動かしながら 2 粒放つ 2 粒とも不透明なので、
        # 重なった所には手前の粒だけが見える 半透明の粒の重なりは、順を替えても明るさが同じ
        image = draw(6, emitter_x=_keys((0, -30.0), (6, 30.0)), size=120.0, two_tone=True)
        row = image[HEIGHT // 2]
        centre = WIDTH // 2
        # 古い粒は -90 から 30 まで（-30 より右が暗い） 新しい粒は -30 から 90 まで（30 まで明るい）
        assert row[centre - 60] == pytest.approx(255.0, abs=3.0)
        assert row[centre] < 60.0
        assert row[centre + 60] < 60.0

    def test_overlaps_are_mixed_in_srgb(self, draw: Callable[..., np.ndarray]) -> None:
        """半透明の白を 2 枚重ねると sRGB で 0.75 リニアで混ぜると 0.88 まで明るくなる"""
        image = draw(6, transparency=50.0)
        assert image[HEIGHT // 2, WIDTH // 2] == pytest.approx(191.0, abs=3.0)

    def test_a_triangle_turns_around_the_centre_of_its_circle(
        self, draw: Callable[..., np.ndarray]
    ) -> None:
        """絵の範囲の中央で回すと、逆さにした三角形が高さの 1/4 だけずれる（ypt_tri_angle）"""
        upright = draw(0, shape="triangle", size=120.0)
        flipped = draw(0, shape="triangle", size=120.0, rotation=180.0)
        assert np.abs(upright - flipped[::-1, ::-1]).mean() < 1.0

    def test_depth_shrinks_the_picture_and_its_place(self, draw: Callable[..., np.ndarray]) -> None:
        """奥の粒は画面の中央へ寄って小さく見える 1024 奥でどちらも半分"""
        image = draw(0, emitter_x=100.0, emitter_z=1024.0, size=40.0)
        columns = np.flatnonzero(image[HEIGHT // 2] > 127)
        assert columns.mean() - (WIDTH - 1) / 2 == pytest.approx(50.0, abs=1.0)
        assert len(columns) == pytest.approx(20, abs=1)


class TestSaving:
    def test_it_opens_with_the_same_values(self) -> None:
        """保存して開くと値が既定へ戻ると、粒の動きが別の物になる"""
        effect = registry.require(PARTICLE_OUTPUT).create(
            emitter_x=_keys((0, 0.0), (60, 100.0)), tumble=True, seed=7.0
        )
        project = _project(source_effects=(effect,), source=SHAPE.create())
        opened = project_from_dict(project_to_dict(project))
        assert opened.timeline.tracks[0].clips[0].effects == (effect,)


class TestDefinition:
    def test_the_table_cannot_be_mixed_with_another_way_of_drawing(self) -> None:
        """升目の四角や複数パスと両方を持つ定義を通すと、片方が黙って描かれない"""
        quads = Quads(vertex_shader="", table=particle_table)
        for extra in (
            {"passes": 2},
            {"pieces": Pieces(size="size", minimum=4.0, vertex_shader="")},
            {"fragment_shader": None},
        ):
            with pytest.raises(ValueError, match="表の四角"):
                EffectDefinition(
                    **{  # type: ignore[arg-type]
                        "kind": "broken_quads",
                        "label": "壊れた粒",
                        "category": "テスト",
                        "parameters": (TrackSpec("size", "大きさ", 0, 400, 50),),
                        "fragment_shader": "",
                        "quads": quads,
                        **extra,
                    }
                )
