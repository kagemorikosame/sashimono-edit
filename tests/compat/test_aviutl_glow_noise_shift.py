"""AviUtl2 から読んだグロー・発光・ノイズ・色ずれの効き方（#597 #598 #602）

測った数はどれも ``tools/aviutl_filter_probes.py --fifth`` の f5gl・f5hk・f5nz・f5cs の見本を
AviUtl2 v2.1.6a に書き出させて読んだ物 ノイズは乱数なので、画素ではなく明るさの平均と
自己相関で見る 描く試験は llvmpipe でも通るよう、画素の値に幅を持たせる
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import numpy as np
import pytest

from sashimono.compat.aviutl.exo import ExoEntry
from sashimono.compat.aviutl.mapping import _filter
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.io.aliases import Alias
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.io.serialize import FORMAT_VERSION as PROJECT_VERSION
from sashimono.core.io.serialize import (
    NEWEST_FORMAT_VERSION,
    ProjectFileError,
    effect_from_json,
    effect_to_json,
    project_from_dict,
    project_to_dict,
)
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Keyframe,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.sources import SHAPE, source_registry
from sashimono.effects.spec import SelectSpec
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer, RenderQuality
from tests.platform_skips import APPLE_SINE, require_not_apple_software

WIDTH, HEIGHT = 400, 400
CENTRE = 200

#: AviUtl2 v2.1.6a が名前だけの効果を保存したときに埋める既定の値（全部入りの .aup2）
GLOW = {
    "強さ": "40.00",
    "拡散": "50",
    "角度": "25.00",
    "しきい値": "80.0",
    "比率": "100.0",
    "ぼかし": "1",
    "形状": "クロス(4本)",
    "光色": "",
    "光成分のみ": "0",
    "サイズ固定": "0",
}
LIGHT = {
    "強さ": "100.0",
    "拡散": "250",
    "しきい値": "80.0",
    "拡散速度": "0",
    "光色": "",
    "サイズ固定": "0",
}
SHIFT = {"ずれ幅": "5.0", "角度": "90.00", "強さ": "100", "色ずれの種類": "赤緑A"}
NOISE = {
    "強さ": "100.0",
    "速度X": "0.0",
    "速度Y": "0.0",
    "変化速度": "0.0",
    "周期X": "1.00",
    "周期Y": "1.00",
    "しきい値": "0.0",
    "シード": "0",
    "合成モード": "アルファ値と乗算",
    "ノイズの種類": "Type1",
}


def _mapped(
    name: str, defaults: dict[str, str], **change: str
) -> tuple[Effect, CompatibilityReport]:
    report = CompatibilityReport()
    effect = _filter(ExoEntry(name=name, params={**defaults, **change}), (), report)
    assert effect is not None
    return effect, report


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
    """1 クリップ（と下に敷く板）のプロジェクト（400x400）を描く 周りは透明（黒に重ねる）

    ``below`` は下のトラックに敷く素材 ``divisor`` は画質を落とす分母（プレビューの 1/2 など）
    ``blend`` は上のクリップの合成
    """

    def render(
        source: GeneratedSource,
        effects: tuple[Effect, ...] = (),
        *,
        below: GeneratedSource | None = None,
        divisor: int = 1,
        blend: str = "normal",
    ) -> np.ndarray:
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(30))
        )
        tracks = []
        if below is not None:
            plate = Clip(timeline_start=0, duration=10, source=below)
            tracks.append(Track(kind=TrackKind.VIDEO, clips=(plate,)))
        clip = Clip(timeline_start=0, duration=10, source=source, effects=effects, blend_mode=blend)
        tracks.append(Track(kind=TrackKind.VIDEO, clips=(clip,)))
        project = project.with_timeline(
            project.timeline.__class__(rate=project.rate, tracks=tuple(tracks))
        )
        renderer = FrameRenderer(project, context=gl, quality=RenderQuality(divisor))
        try:
            return np.asarray(renderer.render(0))[..., :3].astype(int)
        finally:
            renderer.close()

    return render


def _square(
    size: int, colour: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0)
) -> GeneratedSource:
    return SHAPE.create(shape="rect", width=size, height=size, color=colour)


#: 下のトラックに敷く灰の板（画面いっぱい）
GREY = 0.5
GREY_PLATE = SHAPE.create(shape="rect", width=WIDTH, height=HEIGHT, color=(GREY, GREY, GREY, 1.0))


# --- 読み込み ---------------------------------------------------------------------------


def _source(kind: str) -> GeneratedSource:
    """登録した生成物の既定の形"""
    definition = source_registry.get(kind)
    assert definition is not None
    return definition.create()


class TestReading:
    def test_the_glow_reads_every_item(self) -> None:
        # 角度・比率・ぼかし・形状 は前は写さずに数えていた（全部入りの .aup2 で 1 回ずつ）
        effect, report = _mapped("グロー", GLOW)
        assert effect.params["manner"] == "aviutl_glow"
        assert effect.params["shape"] == "cross4"
        assert effect.params["threshold"].static == pytest.approx(0.8)  # type: ignore[union-attr]
        assert effect.params["spread"].static == pytest.approx(50.0)  # type: ignore[union-attr]
        assert effect.params["tinted"] is False
        assert not report.missing

    def test_the_threshold_is_a_fraction(self) -> None:
        # 前は 80 を値のまま入れ、上限の 1 に止まって白い点もほとんど光らなかった
        effect, _ = _mapped("発光", LIGHT)
        assert effect.params["threshold"].static == pytest.approx(0.8)  # type: ignore[union-attr]
        assert effect.params["spread"].static == pytest.approx(250.0)  # type: ignore[union-attr]
        assert effect.params["manner"] == "aviutl_light"

    def test_a_light_colour_tints_the_light(self) -> None:
        # 光色 が空なら元の色で光る 書いたときだけ光を塗り替える
        effect, _ = _mapped("発光", LIGHT, 光色="ff0000")
        assert effect.params["tinted"] is True

    @pytest.mark.parametrize(
        ("name", "shape"), [("通常", "normal"), ("クロス(12本)", "cross12"), ("ライン", "line")]
    )
    def test_each_glow_shape_is_read(self, name: str, shape: str) -> None:
        # 形状 を読み違えると、AviUtl2 で 12 本の筋だった光が 4 本や丸い靄で出る
        effect, report = _mapped("グロー", GLOW, 形状=name)
        assert effect.params["shape"] == shape
        assert not report.missing

    def test_an_unknown_glow_shape_is_recorded(self) -> None:
        # 逆光 は本体の文字列にあったが、AviUtl2 は既定の クロス(4本) で描いた 選択肢ではない
        _, report = _mapped("グロー", GLOW, 形状="逆光")
        assert report.missing == {"グローの項目: 形状": 1}

    @pytest.mark.parametrize(
        ("name", "pair"),
        [("赤緑A", "rg_a"), ("赤青A", "rb_a"), ("緑青A", "gb_a"), ("緑青B", "gb_b")],
    )
    def test_each_colour_shift_kind_is_read(self, name: str, pair: str) -> None:
        # 色の組を読み違えると、赤と緑がずれていた所で別の色がずれる
        effect, report = _mapped("色ずれ", SHIFT, 色ずれの種類=name)
        assert (effect.params["manner"], effect.params["pair"]) == ("aviutl", pair)
        assert not report.missing

    def test_the_noise_reads_every_item(self) -> None:
        # 周期X・周期Y・合成モード・ノイズの種類 は前は写さずに数えていた
        effect, report = _mapped(
            "ノイズ", NOISE, 周期X="3.00", 合成モード="明るさと乗算", ノイズの種類="Type5"
        )
        assert effect.params["manner"] == "aviutl"
        assert effect.params["period_x"].static == pytest.approx(3.0)  # type: ignore[union-attr]
        assert (effect.params["blend"], effect.params["noise_type"]) == ("brightness", "type5")
        assert not report.missing


# --- 前の作品の見た目と保存 --------------------------------------------------------------


class TestKeepingOldLooks:
    @pytest.mark.parametrize("kind", ["glow", "noise", "color_shift", "fill"])
    def test_an_old_effect_opens_in_the_native_manner(self, kind: str) -> None:
        # 前の版の .sme は効き方の欄を持たない 標準で開かないと、手で置いた効果の見た目が変わる
        old = effect_from_json({"kind": kind, "params": {}})
        definition = registry.get(kind)
        assert definition is not None
        spec = definition.spec("manner")
        assert spec is not None
        assert spec.coerce(old.params.get("manner", spec.default_value())) == "native"

    @pytest.mark.parametrize(
        ("name", "defaults"),
        [("グロー", GLOW), ("発光", LIGHT), ("ノイズ", NOISE), ("色ずれ", SHIFT)],
    )
    def test_the_manner_survives_saving(self, name: str, defaults: dict[str, str]) -> None:
        # 保存して開き直すと標準へ戻ると、読み込んだ作品の見た目が開き直すたびに変わる
        effect, _ = _mapped(name, defaults)
        again = effect_from_json(effect_to_json(effect))
        assert again.params == effect.params

    def test_the_native_glow_still_takes_two_passes(self) -> None:
        # 効き方ごとにパスの数を変えないと、標準のグローまで 8 回通って遅くなる
        definition = registry.get("glow")
        assert definition is not None
        assert definition.passes_for(definition.default_params()) == 2
        assert definition.passes_for({"manner": "aviutl_light"}) == 8
        assert definition.passes_for({"manner": "aviutl_glow", "shape": "normal"}) == 4
        assert definition.passes_for({"manner": "aviutl_glow", "shape": "cross4"}) == 3


# --- 描き方 -----------------------------------------------------------------------------


class TestDrawing:
    def test_the_glow_cross_reaches_as_far_as_aviutl2(
        self, draw: Callable[..., np.ndarray]
    ) -> None:
        # 周りが透明な白い四角 100 の右の縁から 10・14 画素の所（AviUtl2 で 89・59 f5gl40）
        # 前は しきい値 が 1 に止まって光らず 0 だった
        effect, _ = _mapped("グロー", GLOW, 角度="0.00")
        image = draw(_square(100), (effect,))
        assert image[CENTRE, CENTRE + 60, 1] == pytest.approx(89, abs=25)
        assert image[CENTRE, CENTRE + 64, 1] == pytest.approx(59, abs=20)
        # 角度 0 の筋は縦と横だけ 斜めの同じ距離は暗いまま
        assert image[CENTRE - 60, CENTRE + 60, 1] < 10

    def test_the_light_spreads_like_aviutl2(self, draw: Callable[..., np.ndarray]) -> None:
        # 白い四角 100 の右の縁から 10・22 画素の所（AviUtl2 で 54・34 f5hk20）
        effect, _ = _mapped("発光", LIGHT)
        image = draw(_square(100), (effect,))
        assert image[CENTRE, CENTRE + 60, 1] == pytest.approx(54, abs=12)
        assert image[CENTRE, CENTRE + 72, 1] == pytest.approx(34, abs=10)

    def test_the_colour_shift_moves_red_and_green_sideways(
        self, draw: Callable[..., np.ndarray]
    ) -> None:
        # 赤緑A 角度 90 は赤を右、緑を左へずらし、縁は 3 段に透けた（AviUtl2 f5cs02）
        # 前は赤と青を上下へずらしていた
        effect, _ = _mapped("色ずれ", SHIFT)
        image = draw(_square(200), (effect,))
        assert tuple(image[CENTRE, CENTRE + 97]) == pytest.approx((170, 0, 170), abs=4)
        assert tuple(image[CENTRE, CENTRE + 102]) == pytest.approx((85, 0, 0), abs=4)
        assert tuple(image[CENTRE, CENTRE - 102]) == pytest.approx((0, 85, 0), abs=4)
        assert tuple(image[CENTRE - 102, CENTRE]) == pytest.approx((0, 0, 0), abs=4)

    @staticmethod
    def _correlation(grey: np.ndarray, lag: int) -> float:
        centred = grey - grey.mean()
        return float((centred * np.roll(centred, lag, axis=1)).mean() / centred.var())

    def test_the_noise_clouds_match_aviutl2(self, draw: Callable[..., np.ndarray]) -> None:
        # 既定のノイズは平均 0.48〜0.51・散らばり 0.115 の雲で、32 画素離れると 0.48 似ていた
        # 前は画素ごとの細かい粒を白に足し、平均の明るさが 2 倍近くあった（10.4 と 5.29）
        require_not_apple_software(APPLE_SINE)
        effect, _ = _mapped("ノイズ", NOISE)
        image = draw(_square(300), (effect,))
        grey = image[60:340, 60:340, 1].astype(float)
        assert grey.mean() / 255.0 == pytest.approx(0.5, abs=0.08)
        assert grey.std() / 255.0 == pytest.approx(0.115, abs=0.04)
        assert 0.25 < self._correlation(grey, 32) < 0.7

    def test_the_fourth_noise_is_fine_grain(self, draw: Callable[..., np.ndarray]) -> None:
        # Type4 は 1 画素ごとの粒（隣の画素と 0.15 しか似ていなかった）
        effect, _ = _mapped("ノイズ", NOISE, ノイズの種類="Type4")
        image = draw(_square(300), (effect,))
        assert self._correlation(image[60:340, 60:340, 1].astype(float), 1) < 0.35

    def test_the_period_makes_the_clouds_finer(self, draw: Callable[..., np.ndarray]) -> None:
        # 周期 10 は雲を 10 倍細かくする 32 画素離れるとほとんど似ない
        effect, _ = _mapped("ノイズ", NOISE, 周期X="10.00", 周期Y="10.00")
        image = draw(_square(300), (effect,))
        assert abs(self._correlation(image[60:340, 60:340, 1].astype(float), 32)) < 0.2


class TestTransparentSurroundings:
    """光の届かない所は透明のまま残り、下のトラックが見える（PR #643 の指摘）"""

    @pytest.mark.parametrize(
        ("name", "defaults", "change"),
        [
            ("グロー", GLOW, {}),
            ("グロー", GLOW, {"形状": "通常"}),
            ("グロー", GLOW, {"強さ": "0.00"}),
            ("発光", LIGHT, {}),
            ("発光", LIGHT, {"強さ": "0.0"}),
        ],
    )
    def test_the_plate_below_shows_where_no_light_reaches(
        self,
        draw: Callable[..., np.ndarray],
        name: str,
        defaults: dict[str, str],
        change: dict[str, str],
    ) -> None:
        # 前は光を止める上限をそのまま不透明度にも使い、発光は画面の全部が、グローは強さ 0 でも
        # 図形の周りが不透明な黒になって下の灰の板を隠した
        effect, _ = _mapped(name, defaults, **change)
        image = draw(_square(100), (effect,), below=GREY_PLATE)
        plate = draw(_square(1, (0.0, 0.0, 0.0, 0.0)), (), below=GREY_PLATE)
        assert tuple(image[10, 10]) == pytest.approx(tuple(plate[10, 10]), abs=1)
        if change.get("強さ") is not None:
            # 強さ 0 は光が無いので、図形のすぐ外も板のまま
            assert tuple(image[CENTRE, CENTRE + 56]) == pytest.approx(
                tuple(plate[CENTRE, CENTRE + 56]), abs=1
            )
        else:
            # 光の届く所は板より明るくなる（板を隠して黒くしない）
            assert image[CENTRE, CENTRE + 56, 1] > plate[CENTRE, CENTRE + 56, 1]

    def test_the_light_looks_the_same_over_black(self, draw: Callable[..., np.ndarray]) -> None:
        # 不透明度の出し方を変えても、黒の上の光（AviUtl2 と比べた絵）は変わらない
        effect, _ = _mapped("グロー", GLOW, 角度="0.00")
        image = draw(_square(100), (effect,))
        assert image[CENTRE, CENTRE + 60, 1] == pytest.approx(89, abs=25)


class TestColourShiftOverOne:
    """色ずれの B の組は 1 を越える色を出し、合成がそれを受け取る（#648）

    見本は f5cs22_over（灰 128 の板の上の白い四角 ずれ幅 20 角度 90）と f5cs21・f5cs20
    赤を右へ、緑を左へ 20 画素ずらすので、四角の左の縁の外 20 画素は緑だけ（不透明度 1/3）、
    内 20 画素は緑と青（2/3）になる
    """

    LEFT = CENTRE - 100

    def test_the_b_pair_lights_up_over_grey(self, draw: Callable[..., np.ndarray]) -> None:
        # AviUtl2 は緑だけの所を (85, 255, 85)、緑と青の所を (43, 255, 255) に描いた
        # 前は合成で色を 1 に切り、(85, 170, 85) と (43, 213, 213) に沈んでいた
        effect, _ = _mapped("色ずれ", SHIFT, 色ずれの種類="赤緑B", ずれ幅="20.0")
        image = draw(_square(200), (effect,), below=GREY_PLATE)
        assert tuple(image[CENTRE, self.LEFT - 10]) == pytest.approx((85, 255, 85), abs=3)
        assert tuple(image[CENTRE, self.LEFT + 10]) == pytest.approx((43, 255, 255), abs=3)

    def test_the_b_pair_stops_at_its_opacity_over_black(
        self, draw: Callable[..., np.ndarray]
    ) -> None:
        # 透明な所では色が 1 で止まり、不透明度の分だけ光る（AviUtl2 で 85 と 170）
        # 越えた分を透明な所に溜めると、黒の上で 255 まで明るく飛ぶ
        effect, _ = _mapped("色ずれ", SHIFT, 色ずれの種類="赤緑B", ずれ幅="20.0")
        image = draw(_square(200), (effect,))
        assert tuple(image[CENTRE, self.LEFT - 10]) == pytest.approx((0, 85, 0), abs=3)
        assert tuple(image[CENTRE, self.LEFT + 10]) == pytest.approx((0, 170, 170), abs=3)

    def test_the_a_pair_over_grey_is_unchanged(self, draw: Callable[..., np.ndarray]) -> None:
        # A は色が 1 を越えないので、前と同じふつうの重ね方で描く（AviUtl2 も同じ値）
        effect, _ = _mapped("色ずれ", SHIFT, ずれ幅="20.0")
        image = draw(_square(200), (effect,), below=GREY_PLATE)
        assert tuple(image[CENTRE, self.LEFT - 10]) == pytest.approx((85, 170, 85), abs=3)

    def test_the_b_pair_keeps_coloured_amounts(self, draw: Callable[..., np.ndarray]) -> None:
        # 色の量は sRGB の値で数える 緑 128 の 3 倍が 1 で止まり 85 になる（f5cs21 の升も AviUtl2 で
        # 85） リニアで数えると 70 に沈む
        effect, _ = _mapped("色ずれ", SHIFT, 色ずれの種類="赤緑B", ずれ幅="20.0")
        image = draw(_square(200, (0.0, 0.5, 0.0, 1.0)), (effect,))
        assert image[CENTRE, self.LEFT - 10, 1] == pytest.approx(85, abs=3)

    @pytest.mark.parametrize(
        ("pair", "manner", "blend", "expected"),
        [
            ("rg_b", "aviutl", "normal", "over_unit"),
            ("gb_b", "aviutl", "normal", "over_unit"),
            ("rg_a", "aviutl", "normal", "normal"),
            ("rg_b", "native", "normal", "normal"),
            ("rg_b", "aviutl", "add", "add"),
        ],
    )
    def test_only_the_b_pair_takes_the_slower_way(
        self, pair: str, manner: str, blend: str, expected: str
    ) -> None:
        # 下の絵を写す重ね方は遅いので、1 を越える色を出す物だけが通る
        from sashimono.engine.render.renderer import _blend_of

        effect = self._shift(pair, manner)
        clip = Clip(timeline_start=0, duration=10, source=_square(10), blend_mode=blend)
        assert _blend_of(clip, (effect,)) == expected
        hidden = Effect(kind=effect.kind, params=effect.params, enabled=False)
        assert _blend_of(clip, (hidden,)) == blend

    @staticmethod
    def _shift(pair: str = "rg_b", manner: str = "aviutl") -> Effect:
        effect, _ = _mapped("色ずれ", SHIFT, ずれ幅="20.0")
        return Effect(kind=effect.kind, params={**effect.params, "pair": pair, "manner": manner})

    def test_the_way_follows_the_effects_actually_drawn(self) -> None:
        # 決めるのは描画ごとに GPU へ渡す効果 台本が obj.effect で頼んだ B はクリップに無いが
        # 掛かる クリップに残っていても掛けない効果（置いてから掛ける道の後ろ）では替えない
        from sashimono.engine.render.renderer import _blend_of

        bare = Clip(timeline_start=0, duration=10, source=_square(10))
        assert _blend_of(bare, (self._shift(),)) == "over_unit"
        holding = Clip(timeline_start=0, duration=10, source=_square(10), effects=(self._shift(),))
        assert _blend_of(holding, ()) == "normal"
        # 空の一時の画面へ置くときは止めずに置く
        assert _blend_of(bare, (self._shift(),), staging="normal") == "over_unit_keep"
        assert _blend_of(bare, (), staging="normal") == "normal"
        # 元が通常以外なら、越える物があっても前と同じ通常で置く
        assert _blend_of(bare, (self._shift(),), staging="add") == "normal"

    @pytest.mark.parametrize(("broken", "way"), [(True, "normal"), (False, "over_unit")])
    def test_an_effect_the_gpu_cannot_build_does_not_take_the_slower_way(
        self,
        draw: Callable[..., np.ndarray],
        monkeypatch: pytest.MonkeyPatch,
        broken: bool,
        way: str,
    ) -> None:
        # シェーダを組めない効果は省いて描く それでも越えると数えると、絵は同じまま、全画面の
        # 写しだけが毎フレーム残って遅くなる（PR #668 の CodeRabbit）
        from sashimono.engine.gpu import compositor
        from sashimono.engine.gpu import effects as gpu_effects
        from sashimono.engine.gpu.glutil import Program, ShaderError

        shader = registry.require("color_shift").fragment_shader

        def build(vertex: str, fragment: str) -> Program:
            if broken and fragment == shader:
                raise ShaderError("試験")
            return Program(vertex, fragment)

        ways: list[str] = []
        plain = compositor.Compositor.draw_handle

        def noted(self: compositor.Compositor, *args: Any, **options: Any) -> None:
            ways.append(options.get("blend", "normal"))
            plain(self, *args, **options)

        monkeypatch.setattr(gpu_effects, "Program", build)
        monkeypatch.setattr(compositor.Compositor, "draw_handle", noted)
        draw(_square(200), (self._shift(), registry.require("exposure").create()))
        assert ways == [way]

    def test_a_picture_drawn_as_normal_keeps_its_own_way(self) -> None:
        # 3D の板・直前オブジェクトの写し・フィルタの台本などは、クリップを通常にして中間の
        # 画面へ描く 元が加算なら越える色を見ず前と同じ通常で、元が通常なら越える色を受け取る
        from sashimono.engine.render.renderer import _as_normal, _blend_of

        added = Clip(timeline_start=0, duration=10, source=_square(10), blend_mode="add")
        normal = Clip(timeline_start=0, duration=10, source=_square(10))
        assert _blend_of(_as_normal(added), (self._shift(),)) == "normal"
        assert _blend_of(_as_normal(normal), (self._shift(),)) == "over_unit"
        assert _blend_of(_as_normal(added), (self._shift(),), staging="normal") == "normal"
        assert _as_normal(normal).blend_mode == "normal"

    @pytest.mark.parametrize(
        "stored", ["over_unit", "over_unit_keep", "normal_plain", "replace", "まったく知らない名前"]
    )
    @pytest.mark.parametrize("over_grey", [False, True], ids=["black", "grey"])
    def test_a_name_that_cannot_be_chosen_draws_as_normal(
        self, draw: Callable[..., np.ndarray], stored: str, over_grey: bool
    ) -> None:
        # 選べる合成の一覧に無い名前は、作品やプリセット（読んだ値がそのままクリップに入る）に
        # 書かれていても通常として描く 止めない重ね方を最後に使うと、黒の上の緑だけの縁が 85 で
        # なく 255 まで明るく飛び、ただの係数の通常に落とすと、灰の上の縁が 255 でなく 170 に
        # 沈む 置き換えの印は値ではなく型で持つので、同じ名前の文字列は印にならない
        below = GREY_PLATE if over_grey else None
        normal = draw(_square(200), (self._shift(),), below=below)
        written = draw(_square(200), (self._shift(),), below=below, blend=stored)
        edge = (85, 255, 85) if over_grey else (0, 85, 0)
        assert tuple(normal[CENTRE, self.LEFT - 10]) == pytest.approx(edge, abs=3)
        assert np.abs(written - normal).max() <= 1

    def test_the_heavy_way_follows_the_settled_choice(self) -> None:
        # 越えるかは GPU へ渡すときと同じく確かめた選択肢で見る 知らない「_b」で終わる値は
        # GPU が既定の赤緑A で描くので、下の絵を写す遅い道を通らない
        from sashimono.engine.render.renderer import _blend_of

        bare = Clip(timeline_start=0, duration=10, source=_square(10))
        unknown = self._shift(pair="unknown_b")
        assert _blend_of(bare, (unknown,)) == "normal"
        assert registry.require("color_shift").exceeds_unit_with(unknown.params) is False

    def test_the_plain_mark_reads_as_normal(self) -> None:
        # 印の付いたクリップも、比べる所と保存する所からはふつうの通常に見える
        from sashimono.core.io.serialize import clip_to_json
        from sashimono.engine.render.renderer import _as_normal

        added = Clip(timeline_start=0, duration=10, source=_square(10), blend_mode="add")
        marked = _as_normal(added)
        assert marked.blend_mode == "normal"
        assert clip_to_json(marked)["blend_mode"] == "normal"

    @pytest.fixture
    def scripts(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        return catalog

    def _script(self, scripts: Any, name: str, source: str) -> Effect:
        entry = scripts.add_text(f"aviutl:試験/{name}.anm:0", source)
        return Effect(kind=entry.identifier, params={})

    def test_a_turned_draw_keeps_the_excess_until_it_meets_the_grey(
        self, draw: Callable[..., np.ndarray], scripts: Any
    ) -> None:
        # 台本で回し、オフスクリーン描画の前に B を掛けた描画は、空の一時の画面へ置いてから
        # 灰へ重ねる 置くときに止めると、灰へ足す分が残らず縁が (85, 170, 85) に沈む
        from sashimono.effects.retouch import OFFSCREEN_KIND

        offscreen = registry.require(OFFSCREEN_KIND).create()
        plain = draw(
            _square(200),
            (self._script(scripts, "そのまま", "obj.ox = 0"), self._shift(), offscreen),
            below=GREY_PLATE,
        )
        turned = draw(
            _square(200),
            (self._script(scripts, "回す", "obj.rz = 180"), self._shift(), offscreen),
            below=GREY_PLATE,
        )
        assert tuple(plain[CENTRE, self.LEFT - 10]) == pytest.approx((85, 255, 85), abs=3)
        # 180 度回すと、左の縁の外の緑だけの所は右の縁の外へ来る
        assert tuple(turned[CENTRE, CENTRE + 109]) == pytest.approx((85, 255, 85), abs=3)

    def test_an_added_turned_draw_is_cut_as_before(
        self, draw: Callable[..., np.ndarray], scripts: Any
    ) -> None:
        # 加算のクリップは越えた分の扱いを変えない 一時の画面へ置くときに前と同じく 1 で切り、
        # 後ろの露出が受け取る値も前と同じ 白い四角では、切った B は A と同じ絵になる
        # 切らずに残すと、露出 5% で暗くした後も越えた分が明るく残る
        from sashimono.effects.retouch import OFFSCREEN_KIND

        def drawn(pair: str) -> np.ndarray:
            return draw(
                _square(200),
                (
                    self._script(scripts, f"加算{pair}", "obj.rz = 180"),
                    self._shift(pair),
                    registry.require(OFFSCREEN_KIND).create(),
                    registry.require("exposure").create(amount=5.0),
                ),
                below=GREY_PLATE,
                blend="add",
            )

        cut, plain = drawn("rg_b"), drawn("rg_a")
        assert np.abs(cut - plain).max() <= 2

    def test_a_shift_asked_by_a_script_lights_up_over_grey(
        self, draw: Callable[..., np.ndarray]
    ) -> None:
        # スクリプト制御の obj.effect で頼んだ B（AviUtl2 の効き方）は、クリップの並びに無くても
        # クリップに置いた B と同じ絵になる
        from sashimono.effects.script_control import SCRIPT_CONTROL_KIND

        asked = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("色ずれ", "ずれ幅", 20, "角度", 90, "色ずれの種類", "赤緑B")'
        )
        image = draw(_square(200), (asked,), below=GREY_PLATE)
        assert tuple(image[CENTRE, self.LEFT - 10]) == pytest.approx((85, 255, 85), abs=3)


class TestHiddenAndOutOfRange:
    def test_the_light_ignores_a_hidden_light_only(self, draw: Callable[..., np.ndarray]) -> None:
        # グローで 光成分のみ を入れてから発光へ切り替えると欄は隠れる 残った値で元の絵を
        # 消すと、見えない欄のせいで図形が消える
        effect, _ = _mapped("発光", LIGHT)
        hidden = Effect(effect.kind, params={**effect.params, "light_only": True})
        image = draw(_square(100), (hidden,))
        assert tuple(image[CENTRE, CENTRE]) == (255, 255, 255)
        # 方式を戻すと元の設定が戻るよう、値は消さずに持ったまま
        assert hidden.params["light_only"] is True

    @pytest.mark.parametrize("divisor", [1, 2])
    def test_an_out_of_range_blur_keyframe_is_cut(
        self, draw: Callable[..., np.ndarray], divisor: int
    ) -> None:
        # キーフレームの値は範囲で切られずに届く 切らないと 1 画素に 200 万回読んで GPU が止まる
        # 1/2 画質でも上限 200 と同じ広がりで切る（倍率を掛けないと書き出しの倍に広がる）
        effect, _ = _mapped("グロー", GLOW, しきい値="0.0")
        huge = AnimatedValue(keyframes=(Keyframe(frame=0, value=1_000_000.0),))
        widest = AnimatedValue(keyframes=(Keyframe(frame=0, value=200.0),))
        cut = Effect(effect.kind, params={**effect.params, "blur": huge})
        limit = Effect(effect.kind, params={**effect.params, "blur": widest})
        drawn = draw(_square(100), (cut,), divisor=divisor)
        expected = draw(_square(100), (limit,), divisor=divisor)
        assert np.abs(drawn - expected).max() <= 1


class TestReducedQuality:
    @pytest.mark.parametrize("blend", ["アルファ値と乗算", "明るさと乗算"])
    def test_the_fine_grain_matches_a_shrunk_export(
        self, draw: Callable[..., np.ndarray], blend: str
    ) -> None:
        # Type4 は 1 画素ごとの粒 1/2 画質で出力の 1 画素に 1 点だけ読むと、等倍を縮めた絵より
        # 粒が濃く（散らばりが倍近く）出る 覆う等倍の画素の結果を平均する
        effect, _ = _mapped("ノイズ", NOISE, ノイズの種類="Type4", 合成モード=blend)
        orange = _square(300, (1.0, 0.5, 0.2, 1.0))
        full = draw(orange, (effect,)).astype(float)
        half = draw(orange, (effect,), divisor=2).astype(float)
        shrunk = full.reshape(HEIGHT // 2, 2, WIDTH // 2, 2, 3).mean(axis=(1, 3))
        ours = half[30:170, 30:170, 1]
        expected = shrunk[30:170, 30:170, 1]
        assert ours.mean() == pytest.approx(expected.mean(), abs=4)
        assert ours.std() == pytest.approx(expected.std(), rel=0.25)

    def test_the_darkened_grain_is_not_brighter_than_a_shrunk_export(
        self, draw: Callable[..., np.ndarray]
    ) -> None:
        # 明るさと乗算 を縮めて描くとき、リニアへ戻してから平均すると縮めて書き出した絵
        # （sRGB の値の平均）より明るく出る sRGB のまま平均して 1 回だけ戻す
        effect, _ = _mapped("ノイズ", NOISE, ノイズの種類="Type4", 合成モード="明るさと乗算")
        orange = _square(300, (1.0, 0.5, 0.2, 1.0))
        full = draw(orange, (effect,)).astype(float)
        half = draw(orange, (effect,), divisor=2).astype(float)
        shrunk = full.reshape(HEIGHT // 2, 2, WIDTH // 2, 2, 3).mean(axis=(1, 3))
        for channel in range(3):
            ours = half[30:170, 30:170, channel].mean()
            assert ours == pytest.approx(shrunk[30:170, 30:170, channel].mean(), abs=1.0)

    def test_full_quality_grain_is_unchanged(self, draw: Callable[..., np.ndarray]) -> None:
        # 等倍は 1 点ずつのまま（AviUtl2 と比べた粒の散らばり 48 前後）
        effect, _ = _mapped("ノイズ", NOISE, ノイズの種類="Type4")
        grey = draw(_square(300), (effect,))[60:340, 60:340, 1].astype(float)
        assert grey.std() == pytest.approx(48, abs=8)


class TestKeepingNativeLooks:
    """標準の効き方の絵と読み込みは前の版と変えない（PR #643 の指摘）"""

    @pytest.mark.parametrize(
        ("kind", "name"),
        [("noise", "period_x"), ("noise", "threshold"), ("glow", "angle"), ("glow", "spread")],
    )
    def test_a_huge_number_in_an_unused_field_does_not_stop_drawing(
        self, draw: Callable[..., np.ndarray], kind: str, name: str
    ) -> None:
        # float に収まらない整数が互換用の欄に入っていると、標準の効き方でも uniform へ渡す
        # 所で例外になり、描画が止まった 欄の既定として扱い、標準の絵のまま描く
        if kind == "noise":
            require_not_apple_software(APPLE_SINE)
        broken = Effect(kind, params={name: 10**400})
        image = draw(_square(100), (broken,))
        expected = draw(_square(100), (Effect(kind),))
        assert np.abs(image - expected).max() <= 1

    def test_a_huge_number_in_a_file_is_refused(self) -> None:
        # 作品の中の桁外れの数は、OverflowError で落ちずに壊れたファイルとして断る
        with pytest.raises(ProjectFileError, match="大きすぎる"):
            effect_from_json(
                {"kind": "noise", "params": {"period_x": {"static": 10**400, "keyframes": []}}}
            )

    @pytest.mark.parametrize(
        "raw", [10**400, [1.0, 10**400]], ids=["bare_integer", "list_of_numbers"]
    )
    def test_a_huge_bare_number_in_a_file_is_refused(self, raw: object) -> None:
        # 素の整数や数の並びに入った桁外れの数も断る 読み込みを通すと描く所で止まる
        with pytest.raises(ProjectFileError, match="大きすぎる"):
            effect_from_json({"kind": "noise", "params": {"period_x": raw}})

    def test_an_ordinary_integer_is_still_read(self) -> None:
        # 断るのは float に収まらない桁だけ シードなどの整数の欄はこれまでどおり読む
        effect = effect_from_json({"kind": "noise", "params": {"seed": 2**62}})
        assert effect.params["seed"] == 2**62

    def test_the_diffused_light_is_still_cut_at_96(self) -> None:
        # 拡散光 は標準のグローで描く 範囲の上限を AviUtl2 の 拡散 のために広げると、前は 96 で
        # 切っていた値がそのまま通り、読み直した作品の光が前の版より広がる
        effect, _ = _mapped("拡散光", {"強さ": "100", "拡散": "250"})
        assert effect.params.get("manner", "native") == "native"
        assert effect.params["radius"].static == pytest.approx(96.0)  # type: ignore[union-attr]
        assert effect.params["spread"].static == pytest.approx(50.0)  # type: ignore[union-attr]

    def test_a_preset_with_an_aviutl_manner_is_refused_by_older_versions(self) -> None:
        # 0.2.9 までの本体は効き方の欄を捨てて標準の効き方で黙って当てるので、新しい版で書く
        aviutl, _ = _mapped("グロー", GLOW)
        written = Preset(name="互換", effects=(aviutl,)).to_dict()
        assert written["version"] == PRESET_VERSION
        assert Preset.from_dict(json.loads(json.dumps(written))).effects == (aviutl,)
        # 標準の効き方だけの物は前と同じ版 前の版でもこれまでどおり読める
        assert Preset(name="標準", effects=(Effect("glow"),)).to_dict()["version"] == 1
        # 単色化 の明るさのそろえ方（#593）も同じ 前の版は Rec.709 でそろえて淡い色にする
        # 0.2.10 の段は 1 つなので、ほかの効き方と同じ版 5 で書く
        fill = Effect("fill", params={"keep_luma": True, "manner": "aviutl"})
        assert Preset(name="互換", effects=(fill,)).to_dict()["version"] == PRESET_VERSION == 5
        native_noise = Effect("noise", params={"manner": "native"})
        assert Preset(name="標準", effects=(native_noise,)).to_dict()["version"] == 1

    def test_a_preset_with_an_aviutl_3d_manner_is_refused_by_older_versions(self) -> None:
        # 変形の傾ける順・奥行きとカメラ制御（#592）も、0.2.9 は黙って標準の平らな絵で描く
        # 傾ける順は X と Y で同時に傾ける時だけ絵を変える（作品の版と同じ判定） 傾けない変形は
        # AviUtl2 から読んだ物（どれも aviutl を持つ）でも前の版と同じ絵なので版を上げない
        transform = Effect("transform", params={"manner": "aviutl"})
        assert Preset(name="互換", effects=(transform,)).to_dict()["version"] == 1
        tilted = Effect(
            "transform",
            params={
                "manner": "aviutl",
                "rotation_x": AnimatedValue(30.0),
                "rotation_y": AnimatedValue(40.0),
            },
        )
        assert Preset(name="互換", effects=(tilted,)).to_dict()["version"] == PRESET_VERSION
        camera = GeneratedSource(kind="camera_control", params={"manner": "aviutl"})
        assert Preset(name="互換", source=camera).to_dict()["version"] == PRESET_VERSION
        plain = GeneratedSource(kind="camera_control", params={"manner": "native"})
        assert Preset(name="標準", source=plain).to_dict()["version"] == PRESET_VERSION
        # 標準の傾ける順で奥へ置いた変形も、0.2.9 は Z を知らずに画面の面へ描く
        deep = Effect("transform", params={"manner": "native", "pos_z": AnimatedValue(300.0)})
        assert Preset(name="奥", effects=(deep,)).to_dict()["version"] == PRESET_VERSION
        centred = Effect("transform", params={"anchor_z": AnimatedValue(-50.0)})
        assert Preset(name="奥", effects=(centred,)).to_dict()["version"] == PRESET_VERSION
        # 普通の変形は前の版のまま
        flat = Effect("transform", params={"manner": "native", "pos_z": AnimatedValue(0.0)})
        assert Preset(name="平ら", effects=(flat,)).to_dict()["version"] == 1

    @pytest.mark.parametrize(
        "kind",
        sorted(
            definition.kind
            for definition in registry.all()
            if definition.category == registry.require("shape_cube_3d").category
        ),
    )
    def test_a_preset_with_a_3d_effect_is_refused_by_older_versions(self, kind: str) -> None:
        # 3D の光・カメラの動き・材質・立体（#592）は 0.2.9 が知らない種類で、黙って無い物として
        # 平らな絵を当てる 標準の効き方の立方体でも同じなので、種類で版 5 にする
        effect = registry.require(kind).create()
        assert Preset(name="3D", effects=(effect,)).to_dict()["version"] == PRESET_VERSION

    @pytest.mark.parametrize("kind", ["props_3d", "model_3d"])
    def test_a_preset_with_only_a_3d_source_is_refused_by_older_versions(self, kind: str) -> None:
        # ランダム小物配置とモデルファイルだけのプリセットも、0.2.9 は知らずに何も無い所を当てる
        # （#654 の CodeRabbit の講評） 種類で版 5 にする
        source = _source(kind)
        assert Preset(name="3D", source=source).to_dict()["version"] == PRESET_VERSION

    def test_every_3d_kind_is_counted_in_the_project_version(self) -> None:
        # 作品の版 12 の表は文字で持つ（コア層は effects を import しない） 3D の種類を足して
        # 表に書き忘れると、その種類だけの作品が 11 で書かれ、11 を読む本体が欠けた絵で開く
        from sashimono.core.io.serialize import NEWER_KINDS
        from sashimono.effects.sources import MODEL_KIND, PROPS_KIND
        from sashimono.effects.space import SPACE_EFFECTS

        assert {*SPACE_EFFECTS, PROPS_KIND, MODEL_KIND} <= NEWER_KINDS

    @pytest.mark.parametrize(
        "kind",
        [
            "shape_cube_3d",
            "shape_sphere_3d",
            "deform_3d",
            "material_3d",
            "camera_option",
            "props_3d",
            "model_3d",
        ],
    )
    def test_a_project_with_only_a_3d_kind_is_written_as_twelve(self, kind: str) -> None:
        # カメラ制御の無い作品でも、3D の種類を使えば 12 で書く 11 で書くと、11 を読む本体が版で
        # 断れず、立体や小物やモデルの無い絵を正しい物として開く（#654 の CodeRabbit の講評）
        from sashimono.core.commands import AddClip, AddTrack
        from sashimono.core.io.serialize import (
            FORMAT_VERSION,
            NEWEST_FORMAT_VERSION,
            project_version,
        )
        from sashimono.core.model import Clip, Project, Track, TrackKind

        track = Track(TrackKind.VIDEO, "V1")
        project = AddTrack(track).apply(Project.create())
        if source_registry.get(kind) is not None:
            clip = Clip(timeline_start=0, duration=30, source=_source(kind))
        else:
            text = _source("text")
            clip = Clip(
                timeline_start=0,
                duration=30,
                source=text,
                effects=(registry.require(kind).create(),),
            )
        plain = AddClip(
            track.id, Clip(timeline_start=0, duration=30, source=_source("text"))
        ).apply(project)
        assert project_version(plain) == FORMAT_VERSION
        assert project_version(AddClip(track.id, clip).apply(project)) == NEWEST_FORMAT_VERSION

    @pytest.mark.parametrize(
        "effect",
        [
            # 描く側が知らない効き方は標準へ戻すので、前の版と同じ絵になる
            Effect("glow", params={"manner": "aviutl_noise"}),
            # 効き方を持たない種類 スクリプトの欄が同じ名前を持つ物も含む
            Effect("blur", params={"manner": "aviutl"}),
            Effect("script", params={"manner": AnimatedValue(static=50.0)}),
        ],
        ids=["unknown_manner", "other_kind", "script_number"],
    )
    def test_only_a_known_manner_raises_the_preset_version(self, effect: Effect) -> None:
        # 新しい版は前の版が黙って違う絵にする物だけ 上げすぎると前の版で読めるプリセットが消える
        assert Preset(name="前と同じ", effects=(effect,)).to_dict()["version"] == 1

    def test_the_preset_manners_match_the_effects(self) -> None:
        # 版を決める表とエフェクトの選択肢がずれると、新しい効き方のプリセットが前の版へ黙って届く
        from sashimono.core.io.serialize import NEWER_PARAMS

        for kind, manners in (
            (kind, frozenset(fields["manner"][1:]))  # type: ignore[index]
            for kind, fields in NEWER_PARAMS.items()
            if "manner" in fields
        ):
            # カメラ制御は生成オブジェクトの効き方（#592）
            definition = registry.get(kind) or source_registry.get(kind)
            assert definition is not None
            spec = definition.spec("manner")
            assert isinstance(spec, SelectSpec)
            assert {key for key, _ in spec.choices} - {"native"} == manners

    def test_a_project_with_an_aviutl_manner_is_refused_by_older_versions(self) -> None:
        # 10 までの本体は効き方の欄を知らずに標準の効き方で描き、読み込んだ作品を黙って違う
        # 見た目で開く 12 で書いて「更新してください」で止めさせる
        aviutl, _ = _mapped("グロー", GLOW)
        clip = Clip(timeline_start=0, duration=10, source=_square(100), effects=(aviutl,))
        project = Project.create()
        project = project.with_timeline(
            project.timeline.__class__(
                rate=project.rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),)
            )
        )
        written = project_to_dict(project)
        assert written["version"] == NEWEST_FORMAT_VERSION > PROJECT_VERSION
        back = project_from_dict(json.loads(json.dumps(written)))
        assert back.timeline.tracks[0].clips[0].effects[0].params == aviutl.params
        with pytest.raises(ProjectFileError, match="更新"):
            project_from_dict({**written, "version": NEWEST_FORMAT_VERSION + 1})

    def test_only_a_project_with_the_fill_manner_is_written_as_twelve(self) -> None:
        """壊れると、単色化 の AviUtl2 の効き方を使わない作品まで版 12 で書き、10 を読む本体
        （0.2.9）で開けなくなる 使った作品を 10 で書くと、10 を読む本体が黙って標準の単色化で描く
        （シーンの中に置いた物も数える）"""
        from dataclasses import replace

        from sashimono.core.model.project import Scene

        def holding(*effects: Effect) -> Project:
            project = Project.create()
            clip = Clip(timeline_start=0, duration=10, source=_square(100), effects=effects)
            inner = replace(project.timeline, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),))
            return replace(project, scenes=(Scene(name="場面", timeline=inner),))

        native_fill = Effect("fill", params={"keep_luma": True, "manner": "native"})
        assert project_to_dict(holding(native_fill))["version"] == 10
        aviutl_fill = Effect("fill", params={"keep_luma": True, "manner": "aviutl"})
        written = project_to_dict(holding(aviutl_fill))
        assert written["version"] == NEWEST_FORMAT_VERSION == 12
        assert (
            project_from_dict(json.loads(json.dumps(written)))
            .scenes[0]
            .timeline.tracks[0]
            .clips[0]
            .effects[0]
            .params
            == aviutl_fill.params
        )
        clip = Clip(timeline_start=0, duration=10, source=_square(100), effects=(aviutl_fill,))
        assert Alias.of("単色", clip).to_dict()["clip_version"] == 12

    def test_an_alias_with_an_aviutl_manner_is_refused_by_older_versions(self) -> None:
        # エイリアスのクリップも作品と同じ版で書く 10 までの本体は clip_version 12 を読まずに断る
        aviutl, _ = _mapped("ノイズ", NOISE)
        clip = Clip(timeline_start=0, duration=10, source=_square(100), effects=(aviutl,))
        written = Alias.of("互換のノイズ", clip).to_dict()
        assert written["clip_version"] == NEWEST_FORMAT_VERSION > PROJECT_VERSION
        assert Alias.from_dict(json.loads(json.dumps(written))).clip.effects[0].params == (
            aviutl.params
        )
        with pytest.raises(ProjectFileError, match="新しい版"):
            Alias.from_dict({**written, "clip_version": NEWEST_FORMAT_VERSION + 1})


def _unused(kind: str, **params: Any) -> frozenset[str]:
    definition = registry.get(kind)
    assert definition is not None
    return definition.unused_names(params)


def test_the_panel_hides_the_other_manner() -> None:
    # 標準の効き方に AviUtl2 の欄が並ぶと、どれを動かせば絵が変わるのか分からない
    assert "shape" in _unused("glow", manner="native")
    assert "shape" not in _unused("glow", manner="aviutl_glow")
    assert "period_x" in _unused("noise", manner="native")
    assert "monochrome" in _unused("noise", manner="aviutl")
    assert "pair" in _unused("color_shift", manner="native")
    assert "order" in _unused("color_shift", manner="aviutl")
