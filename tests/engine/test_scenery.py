"""風景の生成物（雪・雨・雲・水面・フレア・レンズフレア・走査線）と周辺ボケ光量（#595）

形と数は AviUtl2 に描かせた絵の測りで合わせてある（:mod:`sashimono.effects.scenery`）
ここでは測りの値そのものではなく、壊れたときに分かる筋を見る 何も描かない・
動かない・層の数だけ明るさがずれる・保存して開くと中身が消える
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, ClassVar

import numpy as np
import pytest

from sashimono.core.io import project_from_dict, project_to_dict
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Interpolation,
    Keyframe,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.definition import EffectDefinition
from sashimono.effects.scenery import (
    CLOUDS,
    FLARE,
    LENS_FLARE,
    PREVIEW_RAIN_PASSES,
    RAIN,
    SCANLINES,
    SCENERY,
    SNOW,
    SPREAD_LIMIT,
    SPREAD_PEAK,
    VIGNETTE,
    drawing_kind,
    rain_passes,
    with_scenery,
)
from sashimono.effects.sources import FILTER, SourceDefinition, source_registry
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer

SETTINGS = ProjectSettings(width=192, height=108, frame_rate=FrameRate(60))
WIDE = ProjectSettings(width=960, height=540, frame_rate=FrameRate(60))
SMALL = ProjectSettings(width=640, height=360, frame_rate=FrameRate(60))


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _project(*clips: Clip, settings: ProjectSettings = SETTINGS) -> Project:
    project = Project.create(settings)
    tracks = tuple(
        Track(TrackKind.VIDEO, f"V{index}", (clip,)) for index, clip in enumerate(clips, 1)
    )
    return replace(project, timeline=replace(project.timeline, tracks=tracks))


def _clip(source: GeneratedSource, *, effects: tuple[Effect, ...] = ()) -> Clip:
    return Clip(timeline_start=0, duration=120, source=source, effects=effects)


def _render(project: Project, context: OffscreenGLContext, *frames: int) -> list[np.ndarray]:
    renderer = FrameRenderer(project, context=context)
    try:
        return [renderer.render(frame).astype(np.float64) for frame in frames]
    finally:
        renderer.close()


def _white() -> GeneratedSource:
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "rect",
            "color": (1.0, 1.0, 1.0, 1.0),
            "width": AnimatedValue(4000.0),
            "height": AnimatedValue(4000.0),
        },
    )


def _grey(level: float) -> GeneratedSource:
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "rect",
            "color": (level, level, level, 1.0),
            "width": AnimatedValue(4000.0),
            "height": AnimatedValue(4000.0),
        },
    )


class TestDefinitions:
    def test_every_generator_is_a_source_with_a_hidden_drawing_effect(self) -> None:
        # 描くエフェクトは一覧に出さない 出すと、ふつうのクリップに掛けて絵を上書きできてしまう
        listed = {definition.kind for definition in registry.all()}
        for source in SCENERY:
            assert source_registry.get(source.kind) is source
            drawing = registry.get(drawing_kind(source.kind))
            assert drawing is not None
            assert drawing.kind not in listed
        assert VIGNETTE in listed

    def test_drawing_is_put_in_front_of_the_users_effects(self) -> None:
        """描く物が後ろに来ると、利用者のエフェクトが透明な絵に掛かって効かない"""
        blur = registry.require("blur").create()
        clip = _clip(SNOW.create(count=10.0), effects=(blur,))
        drawn = with_scenery(clip)
        assert [effect.kind for effect in drawn.effects] == [drawing_kind("snow"), "blur"]
        # 識別子は描くたびに変わらない（エフェクトごとに覚えた物を作り直さない）
        assert with_scenery(clip).effects[0].id == drawn.effects[0].id
        assert drawn.effects[0].params["count"] == AnimatedValue(10.0)

    def test_other_clips_are_left_alone(self) -> None:
        """ほかのクリップまで作り直すと、描くたびに無駄な複製が増える"""
        clip = _clip(_white())
        assert with_scenery(clip) is clip

    def test_a_saved_generator_opens_with_the_same_values(self) -> None:
        """保存して開くと値が既定へ戻ると、作った風景が別の物になる"""
        source = SNOW.create(count=321.0, color=(1.0, 0.0, 0.0, 1.0))
        project = _project(_clip(source))
        reopened = project_from_dict(project_to_dict(project))
        clip = reopened.timeline.tracks[0].clips[0]
        assert clip.source == source


class TestDrawing:
    def test_scanlines_draw_a_line_of_two_pixels_every_four(
        self, gl_context: OffscreenGLContext
    ) -> None:
        # AviUtl2 の既定（ライン幅 2・間隔補正 0）は上から 1〜2 行目、5〜6 行目に引いた（gsc01）
        line = SCANLINES.create(strength=100.0)
        (image,) = _render(_project(_clip(_white()), _clip(line)), gl_context, 0)
        column = image[:12, 96, 0]
        assert list(np.round(column / 255.0).astype(int)) == [1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0, 1]

    def test_scanlines_with_a_negative_gap_cover_everything(
        self, gl_context: OffscreenGLContext
    ) -> None:
        """周期が幅より短いときに線を引くと、全面にならず縞が残る"""
        line = SCANLINES.create(strength=40.0, gap=-50.0)
        (image,) = _render(_project(_clip(_white()), _clip(line)), gl_context, 0)
        # 白に黒を 40% 重ねた色 sRGB で 153（gsc04）
        assert abs(float(image[50, 50, 0]) - 153.0) <= 2.0
        assert float(image[:, :, 0].std()) < 1.0

    @pytest.mark.parametrize("source", SCENERY, ids=lambda source: source.kind)
    def test_every_generator_draws_something(
        self, gl_context: OffscreenGLContext, source: SourceDefinition
    ) -> None:
        """シェーダを組めないと、置いても何も出ない"""
        if source is SCANLINES:
            (image,) = _render(_project(_clip(_white()), _clip(source.create())), gl_context, 30)
            assert float(image[:, :, 0].min()) < 250.0
        else:
            (image,) = _render(_project(_clip(source.create())), gl_context, 30)
            assert float(image[:, :, :3].max()) > 20.0

    def test_snow_falls(self, gl_context: OffscreenGLContext) -> None:
        # 速さ 8 の手前の粒は 1 秒に 900 画素落ちる 30 フレーム後は別の絵になる
        snow = SNOW.create(count=20.0, depth=0.0, sway_width=0.0)
        first, later = _render(_project(_clip(snow)), gl_context, 0, 30)
        assert float(np.abs(first - later).mean()) > 1.0

    def test_vignette_darkens_the_corners_only(self, gl_context: OffscreenGLContext) -> None:
        """中央まで暗くなると、下の絵全体の明るさが変わる"""
        vignette = registry.require(VIGNETTE).create(light=0.0, blur=0.0)
        filter_clip = _clip(FILTER.create(), effects=(vignette,))
        (image,) = _render(_project(_clip(_grey(0.8)), filter_clip), gl_context, 0)
        centre = float(image[54, 96, 0])
        corner = float(image[0, 0, 0])
        (plain,) = _render(_project(_clip(_grey(0.8))), gl_context, 0)
        assert abs(centre - float(plain[54, 96, 0])) <= 2.0
        # 光量 0 の角は AviUtl2 で元の 0.07 倍ほど（gvg03）
        assert corner < 0.25 * float(plain[0, 0, 0])


class TestReach:
    """粒や筋が自分の升目からはみ出しても欠けない（PR #652 の指摘）"""

    def test_swaying_snow_keeps_its_flakes(self, gl_context: OffscreenGLContext) -> None:
        """隣の升目までしか調べないと、ゆらぎで遠くへ動いた粒が消える"""

        def lit(sway: float) -> float:
            snow = SNOW.create(count=120.0, depth=0.0, speed=0.0, sway_width=sway, size=40.0)
            (image,) = _render(_project(_clip(snow)), gl_context, 20)
            return float(image[:, :, 0].mean())

        still, swaying = lit(0.0), lit(40.0)
        assert still > 1.0
        assert swaying > 0.6 * still

    def test_slanted_rain_keeps_its_streaks(self, gl_context: OffscreenGLContext) -> None:
        """升目 2 つ横までしか調べないと、傾いた長い筋が途中で切れる"""

        def lit(direction: float) -> float:
            rain = RAIN.create(
                depth=0.0, speed=4.0, streak_length=20.0, direction=direction, spread=0.0
            )
            # 筋は 2 画素ほどの細さ 小さい絵では画素の間に落ちて数えられない
            (image,) = _render(_project(_clip(rain), settings=WIDE), gl_context, 20)
            return float(image[:, :, 0].mean())

        upright, slanted = lit(0.0), lit(40.0)
        assert upright > 0.5
        assert slanted > 0.6 * upright

    def test_many_swaying_flakes_on_a_small_screen_are_kept(
        self, gl_context: OffscreenGLContext
    ) -> None:
        """升目が小さいと、ゆらぎ幅の上限（1000 画素）は 86 升先になる 48 升で止めると粒が消える"""

        def lit(sway: float) -> float:
            snow = SNOW.create(count=20000.0, depth=0.0, speed=0.0, sway_width=sway, size=3.0)
            (image,) = _render(_project(_clip(snow), settings=SMALL), gl_context, 20)
            return float(image[:, :, 0].mean())

        still, swaying = lit(0.0), lit(100.0)
        assert still > 1.0
        assert swaying > 0.8 * still

    def test_long_fast_slanted_rain_keeps_its_tails(self, gl_context: OffscreenGLContext) -> None:
        """画面の縦で升目を切ると、速く長い筋は横へ 190 升ほど伸び、調べる上限で尾が切れる"""

        def lit(direction: float) -> float:
            rain = RAIN.create(
                depth=0.0, speed=10.0, streak_length=22.0, direction=direction, spread=0.0
            )
            (image,) = _render(_project(_clip(rain), settings=WIDE), gl_context, 20)
            return float(image[:, :, 0].mean())

        upright, slanted = lit(0.0), lit(40.0)
        assert upright > 0.5
        assert slanted > 0.8 * upright

    def test_very_long_spread_rain_keeps_its_tails(self, gl_context: OffscreenGLContext) -> None:
        """速く長い筋を大きく散らすと横へ 1 万画素ほど伸びる 96 升で止めると筋が見えない

        速さ 50・長さ 30・拡散 180・個数 300 は、どれも項目の範囲の中
        小さい絵で描くのは、CI の llvmpipe で 640x360 だと 1 本 70 秒を超え、並んで走る
        時間に敏い試験（外の AI の通り道など）まで遅らせるため 筋は升目の何百倍も伸びるので、
        小さい絵でも 96 升で止めた作りなら筋が見えない
        """

        def lit(spread: float) -> float:
            rain = RAIN.create(
                count=300.0, speed=50.0, streak_length=30.0, spread=spread, depth=0.0
            )
            (image,) = _render(_project(_clip(rain)), gl_context, 20)
            return float(image[:, :, 0].mean())

        straight, spread = lit(0.0), lit(180.0)
        assert straight > 0.5
        assert spread > 0.8 * straight

    def test_rain_does_not_jump_while_its_spread_moves(
        self, gl_context: OffscreenGLContext
    ) -> None:
        """拡散の今の値で組の数を決めると、拡散 35 と 35.5 の間で組の数が変わり、筋が別の所へ跳ぶ

        拡散だけを少し変えた 2 本の雨の同じフレームは、ほぼ同じ所に筋がある
        """

        def picture(start: float) -> np.ndarray:
            spread = AnimatedValue(
                keyframes=(Keyframe(frame=20, value=start), Keyframe(frame=80, value=60.0))
            )
            rain = RAIN.create(count=40.0, speed=10.0, streak_length=10.0, depth=0.0, spread=0.0)
            rain = replace(rain, params={**rain.params, "spread": spread})
            (image,) = _render(_project(_clip(rain), settings=WIDE), gl_context, 20)
            return image[:, :, 0]

        a, b = picture(35.0), picture(35.5)
        assert float(a.std()) > 5.0
        # 跳ぶと、ほかの筋の並びと比べるのと同じくらい食い違う
        moved = float(np.abs(a - b).mean())
        assert moved < 0.25 * float(np.abs(a - np.roll(a, 37, axis=1)).mean())


class TestFlareColor:
    @pytest.mark.parametrize("source", (FLARE, LENS_FLARE), ids=lambda source: source.kind)
    def test_a_transparent_color_draws_nothing(
        self, gl_context: OffscreenGLContext, source: SourceDefinition
    ) -> None:
        """色の不透明度を見ないと、透明にした光が消えない"""
        (image,) = _render(
            _project(_clip(source.create(color=(1.0, 1.0, 1.0, 0.0)))), gl_context, 30
        )
        assert float(image[:, :, :3].max()) < 2.0


def test_a_scenery_clip_has_a_frame_to_select(gl_context: OffscreenGLContext) -> None:
    """CPU の絵は透明なので、範囲を探すと見つからず選んでも枠が出ない"""
    clip = _clip(FLARE.create())
    renderer = FrameRenderer(_project(clip), context=gl_context)
    try:
        extent = renderer.object_extent(clip, 30)
    finally:
        renderer.close()
    assert extent is not None
    box, size = extent
    assert size == (SETTINGS.width, SETTINGS.height)
    assert box == (0.0, 0.0, float(SETTINGS.width), float(SETTINGS.height))


class TestLightRainPreview:
    """プレビューでは雨を軽く描く（設定 ``light_rain_preview``） 書き出しは指定の拡散のまま"""

    HEAVY: ClassVar[dict[str, float]] = {
        "count": 20000.0,
        "speed": 100.0,
        "streak_length": 100.0,
        "direction": 40.0,
        "spread": 180.0,
        "depth": 0.0,
    }

    def _drawing(self, limit: int | None) -> Effect:
        clip = _clip(RAIN.create(**self.HEAVY))
        drawn = with_scenery(clip, (1920, 1080), limit)
        return drawn.effects[0]

    def test_the_preview_stays_under_the_pass_limit(self) -> None:
        """上限を置かないと、重い雨の 1 枚に 200 回描いてプレビューが数秒固まる"""
        effect = self._drawing(PREVIEW_RAIN_PASSES)
        definition = registry.require(effect.kind)
        assert definition.passes_for(effect.params) <= PREVIEW_RAIN_PASSES
        limit = effect.params[SPREAD_LIMIT]
        assert isinstance(limit, AnimatedValue)
        assert limit.static < 180.0

    def test_the_export_keeps_the_spread(self) -> None:
        """書き出しで狭めると、プレビューで選んだ軽さのせいで作品の見た目が変わる"""
        effect = self._drawing(None)
        definition = registry.require(effect.kind)
        assert SPREAD_LIMIT not in effect.params
        assert definition.passes_for(effect.params) > PREVIEW_RAIN_PASSES

    def test_a_light_rain_is_not_narrowed(self) -> None:
        """上限に収まる雨まで狭めると、軽い雨のプレビューが書き出しと違って見える"""
        clip = _clip(RAIN.create())
        effect = with_scenery(clip, (1920, 1080), PREVIEW_RAIN_PASSES).effects[0]
        limit = effect.params[SPREAD_LIMIT]
        assert isinstance(limit, AnimatedValue) and limit.static == 180.0

    def test_the_renderer_passes_its_limit(self, gl_context: OffscreenGLContext) -> None:
        """設定を切ったプレビュー（上限なし）は書き出しと同じ絵 入れたままなら軽く描く"""
        # 何回かに分けて描く雨なら足りる 重い雨にすると CI の llvmpipe で 1 本 100 秒を超え、
        # 並んで走る時間に敏い試験まで遅らせる
        rain = RAIN.create(count=200.0, speed=20.0, streak_length=20.0, spread=90.0, depth=0.0)
        project = _project(_clip(rain))
        assert rain_passes(with_scenery(_clip(rain), (192, 108)).effects[0].params) > 1
        exact = FrameRenderer(project, context=gl_context)
        light = FrameRenderer(project, context=gl_context, rain_passes=1)
        try:
            same = exact.render(20).astype(np.float64)
            light.set_rain_passes(None)
            assert float(np.abs(light.render(20).astype(np.float64) - same).max()) == 0.0
        finally:
            exact.close()
            light.close()


def _overshooting(start: float, end: float) -> AnimatedValue:
    """0F の ``start`` から 60F の ``end`` へ、行き過ぎて戻る曲線（back）で動く値"""
    return AnimatedValue(
        keyframes=(
            Keyframe(frame=0, value=start, interpolation=Interpolation.EASE_IN, curve="back"),
            Keyframe(frame=60, value=end),
        )
    )


def _rain_drawing(rain: GeneratedSource, screen: tuple[int, int] = (192, 108)) -> Effect:
    return with_scenery(_clip(rain), screen).effects[0]


class TestEstimateFromTheFrame:
    """雨の描く回数と組の数は、描くフレームの値から決める（PR #652 の 6 回目の指摘）"""

    def test_the_peak_spread_takes_the_overshoot(self) -> None:
        """キーの値だけで一番大きい拡散を決めると、行き過ぎた所で組の数が変わって筋が跳ぶ"""
        rain = RAIN.create(spread=0.0)
        rain = replace(rain, params={**rain.params, "spread": _overshooting(170.0, 20.0)})
        spread = rain.params["spread"]
        assert isinstance(spread, AnimatedValue)
        # back の曲線で 170 から 20 へ下げると、動き出しに一度 170 より上へ振れる
        # シェーダは項目の上限 180 で止めるので、見込みも 180 までで足りる
        overshoot = max(spread.at(frame) for frame in range(120))
        peak = _rain_drawing(rain).params[SPREAD_PEAK]
        assert isinstance(peak, AnimatedValue)
        assert peak.static >= min(overshoot, 180.0)
        assert peak.static > 170.0

    @pytest.mark.parametrize(
        ("keys", "length", "interpolation", "curve"),
        [
            (301, 18000, Interpolation.LINEAR, ""),
            (601, 36000, Interpolation.EASE_IN_OUT, "back"),
        ],
        ids=["linear", "back"],
    )
    def test_the_peak_is_found_without_reading_every_frame(
        self,
        monkeypatch: pytest.MonkeyPatch,
        keys: int,
        length: int,
        interpolation: Interpolation,
        curve: str,
    ) -> None:
        """フレームごとに at() で読むと、フレームの数 x キーの数の手間になり、長い雨の初めの
        プレビューが待たされる 読む回数はキーの数と曲線の形の数で決まり、区間の長さによらない"""
        step = length // (keys - 1)
        spread = AnimatedValue(
            keyframes=tuple(
                Keyframe(
                    frame=index * step,
                    value=float(index % 7) * 20.0,
                    interpolation=interpolation,
                    curve=curve,
                )
                for index in range(keys)
            )
        )
        rain = RAIN.create(count=300.0)
        rain = replace(rain, params={**rain.params, "spread": spread})
        clip = Clip(timeline_start=0, duration=length, source=rain)
        reads = [0]
        original = AnimatedValue.at

        def counting(self: AnimatedValue, frame: float) -> float:
            reads[0] += 1
            return original(self, frame)

        monkeypatch.setattr(AnimatedValue, "at", counting)
        peak = with_scenery(clip, (192, 108), PREVIEW_RAIN_PASSES).effects[0].params[SPREAD_PEAK]
        monkeypatch.setattr(AnimatedValue, "at", original)
        # 曲線の山は式から出すので at() は読まない フレームごとなら 1 万回を越える
        assert reads[0] <= 16
        assert isinstance(peak, AnimatedValue)
        assert peak.static >= max(spread.at(frame) for frame in range(0, length, 7))

    @pytest.mark.parametrize(
        "curve", ["back", "elastic", "bounce", "sine"], ids=lambda curve: str(curve)
    )
    @pytest.mark.parametrize(
        "interpolation",
        [Interpolation.EASE_IN, Interpolation.EASE_OUT, Interpolation.EASE_IN_OUT],
        ids=lambda interpolation: str(interpolation.value),
    )
    def test_the_peak_covers_every_frame(self, interpolation: Interpolation, curve: str) -> None:
        """区間を辿って出した山と谷が、フレームごとに読んだ値をどれも外さない"""
        depth = AnimatedValue(
            keyframes=(
                Keyframe(frame=0, value=40.0, interpolation=interpolation, curve=curve),
                Keyframe(frame=37, value=60.0, interpolation=interpolation, curve=curve),
                Keyframe(frame=50, value=45.0),
            )
        )
        rain = replace(RAIN.create(), params={**RAIN.create().params, "depth": depth})
        clip = Clip(timeline_start=0, duration=60, source=rain)
        effect = with_scenery(clip, (192, 108)).effects[0]
        from sashimono.effects import scenery

        spec = scenery._rain_spec("depth")
        low = scenery._read(effect.params, "depth", lowest=True, span=(0, 59))
        high = scenery._read(effect.params, "depth", span=(0, 59))
        values = [scenery._tidy(depth.at(frame), spec) for frame in range(60)]
        assert low <= min(values)
        assert high >= max(values)

    def test_a_bezier_peak_between_samples_sets_the_peak_spread(self) -> None:
        """制御点 (0, -1, 0, 0) で拡散を 100 から 0 へ 6000F 掛けると、151F が 141.42134 ほど
        決まった点で曲線を読むと点の間の山を逃し、そのフレームで組の数が変わる"""
        spread = AnimatedValue(
            keyframes=(
                Keyframe(0, 100.0, Interpolation.BEZIER, (0.0, -1.0, 0.0, 0.0)),
                Keyframe(6000, 0.0),
            )
        )
        rain = replace(RAIN.create(), params={**RAIN.create().params, "spread": spread})
        clip = Clip(timeline_start=0, duration=6001, source=rain)
        peak = with_scenery(clip, (192, 108)).effects[0].params[SPREAD_PEAK]
        assert isinstance(peak, AnimatedValue)
        assert peak.static >= spread.at(151) > 141.4213

    def test_a_held_depth_beyond_the_clip_does_not_narrow_the_preview(self) -> None:
        """120F のクリップで奥行きを 0F:100 から 200F:0 へ保持 見えている 0〜119F はずっと 100
        クリップの外の 0 まで入れると、浅い雨として数えてプレビューの拡散を要らないのに狭める"""
        heavy = {"count": 20000.0, "speed": 100.0, "streak_length": 100.0, "spread": 180.0}
        depth = AnimatedValue(
            keyframes=(Keyframe(0, 100.0, Interpolation.HOLD), Keyframe(200, 0.0)),
        )
        held = RAIN.create(**heavy, depth=100.0)
        moving = replace(held, params={**held.params, "depth": depth})

        def limit(rain: GeneratedSource) -> float:
            clip = Clip(timeline_start=0, duration=120, source=rain)
            value = with_scenery(clip, (1920, 1080), PREVIEW_RAIN_PASSES).effects[0].params
            narrowed = value[SPREAD_LIMIT]
            assert isinstance(narrowed, AnimatedValue)
            return narrowed.static

        assert limit(moving) == limit(held)

    def test_an_overshooting_depth_gets_enough_passes(
        self, gl_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """奥行き 10 から 100 へ back で動かすと 24F は 1.06 ほどになる キーの小さい方（10）で
        見積もると回数が足りず、受け持ちの無い列の筋が欠ける

        描いたときの回数が、24F の奥行きを止めた値で数えた回数に届いているかを見る
        """
        rain = RAIN.create(count=150.0, speed=20.0, streak_length=20.0, spread=180.0)
        depth = _overshooting(10.0, 100.0)
        moving = replace(rain, params={**rain.params, "depth": depth})
        held = replace(rain, params={**rain.params, "depth": AnimatedValue(depth.at(24))})
        assert depth.at(24) < 2.0
        wanted = rain_passes(_rain_drawing(held).params)
        drawn: list[int] = []
        original = EffectDefinition.passes_for

        def spying(self: EffectDefinition, *args: Any, **kwargs: Any) -> int:
            passes = original(self, *args, **kwargs)
            if self.kind == drawing_kind(RAIN.kind):
                drawn.append(passes)
            return passes

        monkeypatch.setattr(EffectDefinition, "passes_for", spying)
        _render(_project(_clip(moving)), gl_context, 24)
        assert drawn
        assert min(drawn) >= wanted

    def test_the_export_draws_every_column(self) -> None:
        """4096 回で切ると、項目の範囲の中の雨（192x108・個数 20000・速度 100・長さ 100・
        拡散 180）で残りの列を受け持つ回が無く、書き出しでも雨が欠ける"""
        rain = RAIN.create(count=20000.0, speed=100.0, streak_length=100.0, depth=0.0, spread=180.0)
        effect = _rain_drawing(rain)
        definition = registry.require(effect.kind)
        passes = definition.passes_for(effect.params)
        assert passes > 4096
        assert passes == rain_passes(effect.params)

    def test_a_tiny_screen_widens_the_cells_and_says_so(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """2x2 の絵では 3500 万回になり、書き出しが終わらない 升目を広げて上限に収め、記録に残す"""
        rain = RAIN.create(count=20000.0, speed=100.0, streak_length=100.0, depth=0.0, spread=180.0)
        with caplog.at_level(logging.WARNING, logger="sashimono.effects.scenery"):
            effect = _rain_drawing(rain, (3, 2))
        definition = registry.require(effect.kind)
        passes = definition.passes_for(effect.params)
        assert passes == rain_passes(effect.params) <= definition.passes
        assert "升目" in caplog.text

    @pytest.mark.parametrize("speed", (1e308, 1e300, float("inf"), 1e20))
    def test_a_huge_speed_is_counted_within_the_range(self, speed: float) -> None:
        """速度 1e308 をそのまま数えると、途中が無限大と 0 割りになって描く前に止まる
        保存の値は変えず、数えるときだけシェーダと同じ形に整える GPU の float に収まらない数は
        既定（4）、収まる数は項目の上限（100）"""
        rain = RAIN.create(count=300.0)
        rain = replace(rain, params={**rain.params, "speed": AnimatedValue(speed)})
        effect = with_scenery(_clip(rain), (192, 108), PREVIEW_RAIN_PASSES).effects[0]
        assert rain.params["speed"] == AnimatedValue(speed)
        assert effect.params[SPREAD_LIMIT] is not None
        used = 4.0 if speed > 1e30 else 100.0
        expected = rain_passes(_rain_drawing(RAIN.create(count=300.0, speed=used)).params)
        assert rain_passes(_rain_drawing(rain).params) == expected

    def test_a_huge_static_speed_narrows_like_the_default(self) -> None:
        """キーの無い速度 1e308 は GPU が既定の 4 で描く 幅として読むと上限の 100 も候補に入り、
        1920x1080・個数 20000・長さ 4・奥行き 10・拡散 180 の軽いプレビューで
        拡散を要らないのに狭める"""

        def limit(speed: AnimatedValue) -> object:
            rain = RAIN.create(count=20000.0, length=4.0, depth=10.0, spread=180.0)
            rain = replace(rain, params={**rain.params, "speed": speed})
            effect = with_scenery(_clip(rain), (1920, 1080), PREVIEW_RAIN_PASSES).effects[0]
            return effect.params[SPREAD_LIMIT]

        assert limit(AnimatedValue(1e308)) == limit(AnimatedValue(4.0))


class TestStoredDrawings:
    """一覧に出さない描くエフェクトは、ファイルに書かれていても描かない（PR #652 の 10 回目）"""

    def test_a_stored_drawing_is_dropped_from_an_ordinary_clip(self) -> None:
        """配布のエイリアスに書かれた描くエフェクトがそのまま走ると、下の絵を読まずに上書きし、
        元の絵が消える 雨なら描く回数の上限も付かない"""
        from sashimono.effects.sources import TEXT

        blur = registry.require("blur").create()
        stored = Effect(kind=drawing_kind(RAIN.kind), params=dict(RAIN.create().params))
        clip = Clip(
            timeline_start=0,
            duration=120,
            source=TEXT.create(text="字"),
            effects=(stored, blur),
            after_effects=(stored,),
        )
        drawn = with_scenery(clip, (192, 108), PREVIEW_RAIN_PASSES)
        assert [effect.kind for effect in drawn.effects] == ["blur"]
        assert drawn.after_effects == ()

    def test_a_drawing_stored_in_a_group_control_is_not_handed_down(self) -> None:
        """グループ制御は元のトラックの物を当てるので with_scenery を通らない 当てると対象の
        クリップの絵を読まずに上書きし、元の絵が消える"""
        from sashimono.effects.sources import GROUP, TEXT
        from sashimono.engine.render.groups import grouped

        blur = registry.require("blur").create()
        stored = Effect(kind=drawing_kind(SNOW.kind), params=dict(SNOW.create().params))
        group = Clip(timeline_start=0, duration=120, source=GROUP.create(), effects=(stored, blur))
        target = Clip(timeline_start=0, duration=120, source=TEXT.create(text="字"))
        track = Track(kind=TrackKind.VIDEO, clips=(group,))
        handed = grouped(target, [(track, group)], 10)
        assert [effect.kind for effect in handed.effects] == ["blur"]

    def test_saved_limits_do_not_thin_the_export(self) -> None:
        """描く回数の上限と拡散の上限は描く側が決める ファイルの生成物に書かれた物を写すと、
        軽くする指定の無い書き出しでも雨の一部が描かれない"""
        from sashimono.effects import scenery

        clean = RAIN.create(count=20000.0, spread=180.0)
        saved = replace(
            clean,
            params={
                **clean.params,
                SPREAD_LIMIT: AnimatedValue(0.0),
                scenery.PASS_LIMIT: 1,
                scenery.CELL_SCALE: AnimatedValue(4.0),
            },
        )
        exported = with_scenery(_clip(saved), (192, 108)).effects[0]
        assert SPREAD_LIMIT not in exported.params
        assert scenery.PASS_LIMIT not in exported.params
        expected = with_scenery(_clip(clean), (192, 108)).effects[0]
        assert exported.params == expected.params
        assert rain_passes(exported.params) == rain_passes(expected.params)

    def test_a_scenery_clip_draws_only_its_own_drawing(self) -> None:
        """保存された描くエフェクトを残すと、上限の付かない雨がもう 1 枚重なる"""
        stored = Effect(kind=drawing_kind(RAIN.kind), params=dict(RAIN.create().params))
        drawn = with_scenery(_clip(RAIN.create(), effects=(stored,)), (192, 108), 2)
        drawings = [effect for effect in drawn.effects if effect.kind == drawing_kind(RAIN.kind)]
        assert len(drawings) == 1
        assert drawings[0].params[SPREAD_LIMIT] is not None


def test_a_script_on_scenery_moves_the_drawn_picture(gl_context: OffscreenGLContext) -> None:
    """風景に積んだスクリプトは、描いた風景を受け取る 透明な絵を渡して後から風景を描くと、
    スクリプトが画素を読めず、動かした結果も描く所が上書きして消す"""
    from sashimono.compat.aviutl import catalog as catalog_module
    from sashimono.compat.aviutl.catalog import ScriptCatalog, set_script_catalog
    from sashimono.core.commands import AddClip, AddTrack

    saved = catalog_module._catalog
    catalog = ScriptCatalog(roots=())
    catalog.add_text("aviutl:試験.anm:寄せる", "obj.ox = 40")
    set_script_catalog(catalog)
    try:
        pictures = []
        for effects in ((), (registry.require("aviutl:試験.anm:寄せる").create(),)):
            clip = Clip(timeline_start=0, duration=30, source=CLOUDS.create(), effects=effects)
            track = Track(TrackKind.VIDEO, "V1")
            settings = ProjectSettings(width=96, height=96, frame_rate=FrameRate(30))
            project = AddTrack(track).apply(Project.create(settings))
            project = AddClip(track.id, clip).apply(project)
            renderer = FrameRenderer(project, context=gl_context)
            try:
                pictures.append(renderer.render(5).astype(int))
            finally:
                renderer.close()
    finally:
        # 戻さないと、後の試験の script_catalog() が試験用の空の一覧を返す
        catalog_module._catalog = saved
        if saved is not None:
            saved.register_all()
    still, moved = pictures
    assert still[:, :56, :3].any()
    # 右へ 40 画素寄せた絵 左の 40 列は何も無く、残りは元の絵の左側
    assert not moved[:, :40, :3].any()
    assert np.abs(moved[:, 40:, :3] - still[:, :56, :3]).max() <= 1


def test_the_light_rain_preference_defaults_on() -> None:
    """既定で切ると、知らない人のプレビューが重い雨で固まる 保存して読み直しても残る"""
    from sashimono.ui.workspace import Preferences, PreferenceStore

    assert Preferences().light_rain_preview is True
    assert PreferenceStore._parse({"light_rain_preview": False}).light_rain_preview is False
